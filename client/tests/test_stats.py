"""`progon stats` (client): its arguments and window, the poll of the VMs, the pool, the output."""

import calendar
import copy
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from progon import reach, server, stats
from progon.config import Config
from progon.errors import UsageError

NOW = float(calendar.timegm((2026, 12, 8, 13, 30, 15)))
FIXTURES = Path(__file__).parent / "fixtures" / "stats"


class ArgumentsTest(unittest.TestCase):
    """`--since`, `--full`, `--json` (FR-009, SC-005)."""

    def test_every_form_of_since_gives_its_start_in_utc_and_its_own_label(self):
        cases = {"12h": NOW - 12 * 3600, "3d": NOW - 3 * 86400, "2w": NOW - 14 * 86400, "1d": NOW - 86400,
                 "52w": NOW - 364 * 86400, "2026-12-01": float(calendar.timegm((2026, 12, 1, 0, 0, 0))),
                 "1970-01-01": 0.0, "1969-12-31": -86400.0, "01d": NOW - 86400,
                 "3000w": NOW - 3000 * 7 * 86400, "0001-01-01": -62135596800.0}
        for text, start in cases.items():
            with self.subTest(since=text):
                for argv in (["--since", text], ["--since=" + text]):
                    options = stats.parse_args(argv, NOW)
                    self.assertEqual((options.since, options.period), (start, text))
        self.assertEqual(stats.parse_args(["--since", "2026-12-01"], NOW).since, 1796083200.0)
        self.assertEqual(server.utc_moment(stats.window_start("0001-01-01", NOW)), "0001-01-01T00:00:00Z")

    def test_without_since_the_window_is_7_days(self):
        options = stats.parse_args([], NOW)
        self.assertEqual((options.since, options.period, options.full, options.json), (NOW - 7 * 86400, "7d",
                                                                                       False, False))

    def test_any_other_since_is_a_usage_error_before_any_vm(self):
        with mock.patch("progon.server.SshTransport", side_effect=AssertionError("a VM was asked")), \
                mock.patch("progon.server.Server.call", side_effect=AssertionError("a VM was asked")):
            for text in ("0d", "-1d", "1.5d", "3m", "HEAD", "main~1", "2026-13-01", "2026-12-1", "", "2026-02-30",
                         "7 d", "d", "1D", "00d", "0000-01-01", "999999w", "9" * 5000 + "d"):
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


# ---- the poll --------------------------------------------------------------------------------

ROOT = "/srv/progon"


def ok(**payload):
    return 0, json.dumps(dict(payload, ok=True)).encode(), b""


def fail(code, exit_code=12):
    return exit_code, json.dumps({"ok": False, "error": {"code": code, "message": "m", "details": {}}}).encode(), b""


SILENT = (255, b"", b"ssh: connect to host h port 22: Connection refused\n")


def distribution(values=()):
    """A distribution of format 1 (protocol §3), written out from its definition: whole seconds up to 20, above that
    the least k with value <= 20 * 1.05^k."""
    exact, geometric = {}, {}
    for value in values:
        if value <= 20:
            exact[value] = exact.get(value, 0) + 1
        else:
            k = 1
            while 20 * 1.05 ** k < value:
                k += 1
            geometric[k] = geometric.get(k, 0) + 1
    return {"n": len(values), "max": max(values) if values else None, "exact": [[k, exact[k]] for k in sorted(exact)],
            "geometric": [[k, geometric[k]] for k in sorted(geometric)], "exact_limit": 20, "alpha": 0.05}


# The verdict buckets of a `stats` document, as protocol §3 lists them.
PROTOCOL_BUCKETS = ("infra", "timeout", "cancelled", "green", "failed", "configuration", "not_green",
                    "baseline_not_confirmed", "other")


def vm_document(**overrides):
    """A VM's short `stats` document of format 1 (protocol §3), every count zero unless given."""
    document = {
        "format": 1, "window": {"since": "2026-12-01T13:30:15Z", "now": "2026-12-08T13:30:15Z"},
        "coverage": {"history": {"enabled_at": "2026-11-01T00:00:00Z", "since": "2026-11-01T00:00:00Z"},
                     "records": {"since": "2026-12-01T13:30:15Z"}, "data_since": None, "incomplete": [],
                     "skipped_lines": 0, "refusals": {"since": "2026-12-01T13:30:15Z", "incomplete_months": []}},
        "ended": 0, "live": 0, "with_outcome": 0, "verdicts": {name: 0 for name in PROTOCOL_BUCKETS}, "oom": 0,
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
    """Each VM ends in exactly one class (US-4, US-5, FR-010, FR-012, SC-006, SC-007)."""

    def classify(self, stats_reply, hello_reply=None):
        transport = Transport({("u@h1", "stats"): stats_reply, ("u@h1", "hello"): hello_reply or SILENT})
        [result] = stats.poll(vms(transport, 1), NOW - 86400, "team", False)
        return result, [command for _, command, _, _ in transport.calls]

    def test_out_of_range_mine_hours_are_a_bad_reply(self):
        for value in (float("inf"), float("nan"), 10 ** 400):
            with self.subTest(value=value):
                result, _ = self.classify(ok(**vm_document(mine=mine(1, 0, value))))
                self.assertEqual((result.status, result.code), (stats.FAILED, server.BAD_REPLY))

    def test_pool_usage_remains_unknown_when_individually_valid_totals_overflow(self):
        healthy = ok(**full_document(ended=1, mine=mine(1, 0, 1e308)))
        transport = Transport({("u@h1", "stats"): healthy, ("u@h2", "stats"): healthy})
        polls = stats.poll(vms(transport, 2), NOW - 86400, "team", True)
        code, out, _ = stats.output(polls, stats.parse_args(["--json"], NOW), "team")
        document = json.loads(out[0])
        self.assertEqual(code, 0)
        self.assertEqual(document["pool"]["ended"], 2)
        self.assertIsNone(document["pool"]["mine"]["cpu_hours"])
        self.assertEqual([vm["mine"]["cpu_hours"] for vm in document["by_vm"]], [1e308, 1e308])

    def test_a_malformed_full_reply_leaves_the_other_vm_in_the_pool(self):
        grant = grant_record("g-1", "2026-12-01T10:02:00Z", "GREEN", 0)
        coverage = dict(vm_document()["coverage"], history={"enabled_at": None, "since": None},
                        incomplete=[{"month": "2026-12", "source": "history", "reason": "missing"}])
        healthy = full_document(
            ended=1, grants=[grant], days=[{"day": "2026-12-01", "grants": 1}], coverage=coverage,
            refusals=[{"refusal": "transient_shortage", "count": 1}],
            verdicts_by_project=[{"project": "demo", "started": cell(green=1), "not_started": cell()}],
            verdicts_by_kind=[{"run_kind": "unit", "started": cell(green=1), "not_started": cell()}],
            expired_by_project=[{"project": "demo", "activation": 0, "lease": 0}],
            expired_by_kind=[{"run_kind": "unit", "activation": 0, "lease": 0}])
        malformed_coverage = dict(coverage, refusals={"incomplete_months": ["2026-12"]})
        cases = [{"coverage": malformed_coverage}, {"days": [{"day": [], "grants": 1}]},
                 {"days": [{"day": "2026-12-01", "grants": -1}]},
                 {"grants": [42]}, {"grants": [dict(grant, grant_id=[])]},
                 {"grants": [dict(grant, outcome="GREEN")]},
                 {"refusals": [{"refusal": "transient_shortage", "count": -1}]},
                 {"expired_by_kind": [{"run_kind": "unit", "activation": [], "lease": 0}]},
                 {"verdicts_by_project": [{"project": "demo", "started": {"verdicts": []}}]}]
        cases.extend({"grants": [dict(grant, **{field: "unknown"})]}
                     for field in ("cpu", "memory_mib", "disk_mib"))
        cases.extend({"grants": [dict(grant, outcome={"verdict": "GREEN", "waited_seconds": seconds})]}
                     for seconds in ("3", -1, 1 << 63))
        for overrides in cases:
            with self.subTest(overrides=overrides):
                transport = Transport({("u@h1", "stats"): ok(**full_document(ended=2, **overrides)),
                                       ("u@h2", "stats"): ok(**healthy)})
                polls = stats.poll(vms(transport, 2), NOW - 86400, "team", True)
                self.assertEqual((polls[0].status, polls[0].code), (stats.FAILED, server.BAD_REPLY))
                code, out, _ = stats.output(polls, stats.parse_args(["--json"], NOW), "team")
                self.assertEqual(code, 0)
                document = json.loads(out[0])
                self.assertEqual(document["pool"]["ended"], 1)
                self.assertEqual([(row["vm"], row["grant_id"]) for row in document["grants"]], [("vm2", "g-1")])

    def test_a_short_reply_with_malformed_refusals_leaves_the_healthy_vm_in_the_pool(self):
        broken = vm_document(ended=8, refusals=[{"refusal": "draining", "count": -1}])
        healthy = vm_document(ended=3)
        transport = Transport({("u@h1", "stats"): ok(**broken), ("u@h2", "stats"): ok(**healthy)})
        polls = stats.poll(vms(transport, 2), NOW - 86400, "team", False)

        code, out, err = stats.output(polls, stats.parse_args([], NOW), "team")

        self.assertEqual((code, err), (0, []))
        self.assertEqual((polls[0].status, polls[0].code), (stats.FAILED, server.BAD_REPLY))
        self.assertIn("3 runs", out[0])
        self.assertIn("vm2 100%", out[0])
        self.assertTrue(any("vm1" in line and server.BAD_REPLY in line for line in out))

    def test_every_outcome_of_a_vm_is_one_class(self):
        daemons = []

        def defect(argv, timeout):
            daemons.append(threading.current_thread().daemon)
            raise ValueError("a defect")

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
            (ok(**vm_document(coverage=dict(vm_document()["coverage"], refusals=None))), None, stats.VALID, None,
             ["stats"]),  # no history to read the refusals from
            (defect, None, stats.FAILED, "ValueError", ["stats"]),  # a defect of the call is this VM's mark only
        ]
        for stats_reply, hello_reply, status, code, commands in cases:
            with self.subTest(status=status, code=code):
                result, calls = self.classify(stats_reply, hello_reply)
                self.assertEqual((result.label, result.status, result.code, calls), ("vm1", status, code, commands))
                self.assertEqual(result.document is not None, status == stats.VALID)
        self.assertEqual(daemons, [True])  # asked from the main thread, on a daemon thread: a stuck VM holds no exit
        # an error with exactly MIN_CALL_SECONDS of the budget left still asks hello, for that second
        ticks = iter([0.0, stats.POLL_SECONDS - stats.MIN_CALL_SECONDS])
        transport = Transport({("u@h1", "stats"): fail("invalid_arguments", 2),
                               ("u@h1", "hello"): ok(features=["export_paths"])})
        result = stats.ask(vms(transport, 1)[0], NOW - 86400, "team", False, mock.Mock(monotonic=lambda: next(ticks)))
        self.assertEqual((result.label, result.status), ("vm1", stats.TOO_OLD))
        self.assertEqual([(command, timeout) for _, command, _, timeout in transport.calls],
                         [("stats", stats.POLL_SECONDS), ("hello", stats.MIN_CALL_SECONDS)])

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
                       {"wait": dict(whole["wait"], n=None)}, {"wait": dict(whole["wait"], exact=[[1, 2, 3]])},
                       {"wait": dict(whole["wait"], exact=[[1, -1]])}, {"capacity": dict(whole["capacity"], cpu="14")},
                       {"peaks": dict(whole["peaks"], memory_mib=-1)},
                       {"coverage": dict(whole["coverage"], history="2026-11-01")},
                       {"coverage": dict(whole["coverage"], skipped_lines=-1)},
                       {"coverage": dict(whole["coverage"], refusals=[])},
                       {"projects": dict(whole["projects"], items=[{"project": 1, "grants": 1}])}):
            with self.subTest(broken=broken):
                result, _ = self.classify(ok(**vm_document(**broken)))
                self.assertEqual((result.status, result.code), (stats.FAILED, "bad_reply"))

    def test_the_repositories_are_optional_and_a_broken_part_of_them_is_left_out_of_the_pool(self):
        # a server before them has none; one not well formed costs only that part, never the answer
        mine_part = {"confirmed": 2, "inferred": 0, "cpu_hours": 1}
        repositories = {"items": [{"repository": "r", "grants": 2}], "rest": 0, "truncated": False}
        for given, counted in ((None, {}), (repositories, {"r": 2}),
                               (dict(repositories, items=[{"repository": 1, "grants": 2}]), {}),
                               (dict(repositories, rest=-1), {})):
            with self.subTest(given=given):
                document = vm_document(ended=2, mine=mine_part)
                if given is not None:
                    document["repositories"] = given
                result, _ = self.classify(ok(**document))
                self.assertEqual(result.status, stats.VALID)
                self.assertEqual(stats.pool([result])["repositories"]["counts"], counted)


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
    """VMs are polled at once, each within its own 15 s from its own start (decision 15)."""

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
        self.assertTrue(all(timeout == 15 for _, command, _, timeout in transport.calls if command == "stats"))

    def test_all_three_requests_are_in_before_any_answer(self):
        clock = GateClock()
        entered, release = set(), threading.Event()

        def held(host):
            def answer(argv, timeout):
                entered.add(host)
                release.wait(10)  # no VM answers until every one has been asked
                return ok(**vm_document())
            return answer

        transport = Transport({("u@h%d" % n, "stats"): held("u@h%d" % n) for n in (1, 2, 3)})
        results = []
        worker = threading.Thread(target=lambda: results.append(stats.poll(vms(transport, 3), NOW, "team", False,
                                                                           clock)), daemon=True)
        worker.start()
        self.wait_for(lambda: entered == {"u@h1", "u@h2", "u@h3"}, "all three asked with no answer yet")
        self.assertEqual(results, [])
        release.set()
        worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual([(r.label, r.status) for r in results[0]],
                         [("vm1", stats.VALID), ("vm2", stats.VALID), ("vm3", stats.VALID)])
        self.assertEqual([timeout for _, command, _, timeout in transport.calls if command == "stats"], [15] * 3)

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


# ---- the pool and the short output ----------------------------------------------------------------------------

def answer(label, **fields):
    return stats.Poll(label, stats.VALID, document=vm_document(**fields))


def mine(confirmed=0, inferred=0, cpu_hours=0):
    return {"confirmed": confirmed, "inferred": inferred, "cpu_hours": cpu_hours}


def projects(items=(), rest=0, truncated=False):
    return {"items": [{"project": name, "grants": count} for name, count in items], "rest": rest,
            "truncated": truncated}


def verdicts(**counts):
    return dict({name: 0 for name in PROTOCOL_BUCKETS}, **counts)


def exact_percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(1, math.ceil(fraction * len(ordered))) - 1]


TWO_VMS = [
    answer("vm1", ended=41, live=4, with_outcome=40, verdicts=verdicts(infra=2, timeout=1, green=37), oom=1,
           expired={"activation": 1, "lease": 0}, mine=mine(3, 1, 2.5), projects=projects([("progon", 2), ("calc", 1)]),
           wait=distribution([0] * 30), preparation=distribution([18] * 10), run=distribution([100] * 41)),
    answer("vm2", ended=59, live=5, with_outcome=57, verdicts=verdicts(cancelled=1, green=56), oom=0,
           expired={"activation": 0, "lease": 1}, mine=mine(2, 0, 1.0), projects=projects([("progon", 2)]),
           wait=distribution([252] * 3), run=distribution([100] * 59)),
]


class ShortOutputTest(unittest.TestCase):
    """The short output: at most 6 lines, the pool over the valid answers (US-1, US-6, INV-1, INV-5, INV-9)."""

    def test_the_pool_line_and_the_rest_read_as_the_mock_up(self):
        polls = TWO_VMS + [stats.Poll("vm3", stats.UNREACHABLE)]
        code, lines = stats.short_lines(polls, "7d", "team")
        self.assertEqual(code, 0)
        self.assertEqual(lines, [
            "pool 7d: 100 runs  vm1 41% vm2 59%  now: 9 running",
            "wait: p50 0s p95 4m12s | prep p50 18s | run p50 1m40s",
            "verdicts: INFRA 2.1% TIMEOUT 1% CANCELLED 1% OOM 1% expired 2% (no verdict: 3%)",
            "you (team): 6 runs 6%, 3.5 cpu·h; top projects (of 5 confirmed): progon 80%, calc 20%",
            "vm3 unreachable",
        ])

    def test_at_most_six_lines_for_any_number_of_vms_and_any_mix_and_the_order_changes_only_the_labels(self):
        kinds = [lambda label: stats.Poll(label, stats.VALID, document=TWO_VMS[0].document),
                 lambda label: stats.Poll(label, stats.VALID, document=TWO_VMS[1].document),
                 lambda label: stats.Poll(label, stats.UNREACHABLE),
                 lambda label: stats.Poll(label, stats.TOO_OLD),
                 lambda label: stats.Poll(label, stats.FAILED, "bad_reply"),
                 lambda label: stats.Poll(label, stats.CORRUPT),
                 lambda label: answer(label, coverage=dict(vm_document()["coverage"], data_since="2026-12-03T00:00:00Z",
                                                           incomplete=[{"month": "2026-11", "source": "history",
                                                                        "reason": "missing"}]))]
        for count in (1, 3, 12):
            for shift in range(len(kinds)):
                with self.subTest(vms=count, shift=shift):
                    makers = [kinds[(shift + index) % len(kinds)] for index in range(count)]
                    polls = [make("vm%d" % index) for index, make in enumerate(makers, 1)]
                    code, lines = stats.short_lines(polls, "7d", "team")
                    self.assertLessEqual(len(lines), 6)
                    self.assertEqual(len([line for line in lines if re.search(r"\bvm\d+\b.*;", line)]),
                                     1 if len(stats.marks(polls)) > 1 else 0)
                    reversed_polls = [make("vm%d" % index) for index, make in enumerate(reversed(makers), 1)]
                    other_code, other = stats.short_lines(reversed_polls, "7d", "team")
                    self.assertEqual(other_code, code)
                    if code == 0:
                        self.assertEqual(other[1:4], lines[1:4])  # nothing of the pool depends on the order
                        self.assertEqual(lines[0].split("  ")[0], other[0].split("  ")[0])
                        self.assertEqual(sorted(re.findall(r"vm\d+ (\S+%)", lines[0])),
                                         sorted(re.findall(r"vm\d+ (\S+%)", other[0])))
                    unlabelled = sorted(re.sub(r"vm\d+", "vmN", mark) for mark in stats.marks(polls))
                    self.assertEqual(unlabelled, sorted(re.sub(r"vm\d+", "vmN", mark)
                                                        for mark in stats.marks(reversed_polls)))

    def test_the_pool_adds_the_valid_answers_only(self):
        polls = TWO_VMS + [stats.Poll("vm3", stats.FAILED, "bad_reply"), stats.Poll("vm4", stats.TOO_OLD)]
        total = stats.pool(polls)
        self.assertEqual((total["ended"], total["live"], total["vms"]), (100, 9, ["vm1", "vm2"]))
        _, lines = stats.short_lines(polls, "3d", "team")
        self.assertEqual(lines[0], "pool 3d: 100 runs  vm1 41% vm2 59%  now: 9 running")

    def test_verdict_shares_count_from_the_grants_with_an_outcome_and_oom_and_expired_from_all(self):
        line = stats.short_lines([answer("vm1", ended=10, with_outcome=1, verdicts=verdicts(timeout=1), oom=1)],
                                 "7d", "team")[1][2]
        self.assertEqual(line, "verdicts: INFRA 0% TIMEOUT 100% CANCELLED 0% OOM 10% expired 0% (no verdict: 90%)")
        line = stats.short_lines([answer("vm1", ended=4, with_outcome=4, verdicts=verdicts(green=4))], "7d", "team")[1][2]
        self.assertEqual(line, "verdicts: INFRA 0% TIMEOUT 0% CANCELLED 0% OOM 0% expired 0%")
        line = stats.short_lines([answer("vm1", ended=100000, with_outcome=100000,
                                         verdicts=verdicts(infra=1, green=99999))], "7d", "team")[1][2]
        self.assertTrue(line.startswith("verdicts: INFRA <0.1% "), line)
        line = stats.short_lines([answer("vm1", ended=3, with_outcome=0)], "7d", "team")[1][2]
        self.assertEqual(line, "verdicts: INFRA - TIMEOUT - CANCELLED - OOM 0% expired 0% (no verdict: 100%)")
        # whole from 10 on, one decimal below it, and 0.05 is the least share printed as a number
        self.assertEqual([stats.percent(part, 2000) for part in (209, 200, 37, 1)], ["10%", "10%", "1.9%", "0.1%"])
        self.assertEqual([stats.hours(value) for value in (10.4, 10, 2.25, 0.3, 0)], ["10", "10", "2.2", "0.3", "0"])

    def test_text_shares_keep_large_counters_and_other_measurements(self):
        scale = 10 ** 400
        cases = ((2 * scale, "20%"), (1, "<0.1%"), (scale * scale, "-"))
        for oom, expected in cases:
            with self.subTest(expected=expected):
                transport = Transport({
                    ("u@h1", "stats"): ok(**vm_document(ended=4 * scale, oom=oom)),
                    ("u@h2", "stats"): ok(**vm_document(ended=6 * scale)),
                })
                polls = stats.poll(vms(transport, 2), NOW - 7 * 86400, "team", False)

                code, lines = stats.short_lines(polls, "7d", "team")

                self.assertEqual(code, 0)
                self.assertIn("vm1 40% vm2 60%", lines[0])
                self.assertIn("OOM " + expected + " expired 0%", lines[2])

    def test_pool_percentiles_come_from_the_merged_distributions(self):
        first, second = [1, 2, 3], [100, 100, 100, 100, 130]
        merged = stats.merge_distributions([distribution(first), distribution(second)])
        self.assertEqual(merged, {"n": 8, "max": 130, "exact": [[1, 1], [2, 1], [3, 1]], "geometric": [[33, 4], [39, 1]],
                                  "exact_limit": 20, "alpha": 0.05})
        own = {"n": 4, "max": 12.5, "exact": [[1, 1], [2, 1]], "geometric": [[1, 1], [3, 1]], "exact_limit": 10,
               "alpha": 0.1}
        without = {"n": 3, "max": 11, "exact": [[2, 2]], "geometric": [[1, 1]]}  # keeps the limit and growth before it
        mixed = stats.merge_distributions([own, without])
        self.assertEqual(mixed, {"n": 7, "max": 12.5, "exact": [[1, 1], [2, 3]], "geometric": [[1, 2], [3, 1]],
                                 "exact_limit": 10, "alpha": 0.1})
        # ranks 1, 4, 6 and 7 of 1 2 2 2 (10, 11] (10, 11] (12.1, 13.31]: a bucket is its upper bound, at most max
        self.assertEqual([stats.percentile(mixed, fraction) for fraction in (0.1, 0.5, 0.8, 0.95)], [1, 2, 11.0, 12.5])
        # without its own limit and growth, those of format 1: (20 * 1.05^8, 20 * 1.05^9], to 3 decimals
        self.assertEqual(stats.percentile({"n": 1, "max": 40, "exact": [], "geometric": [[9, 1]]}, 0.5), 31.027)
        # cells that count fewer than n: the rest is at most max
        self.assertEqual(stats.percentile({"n": 3, "max": 40, "exact": [[1, 1]], "geometric": []}, 0.95), 40)
        for fraction, exact in ((0.5, 100), (0.95, 130)):  # nearest rank over 1 2 3 100 100 100 100 130
            self.assertEqual(exact_percentile(first + second, fraction), exact)
            self.assertLessEqual(abs(stats.percentile(merged, fraction) - exact), max(0.05 * exact, 1))
        # the mean of each VM's p50 (2 and 100) would be 51
        line = stats.short_lines([answer("vm1", ended=3, wait=distribution(first)),
                                  answer("vm2", ended=5, wait=distribution(second))], "7d", "team")[1][1]
        self.assertTrue(line.startswith("wait: p50 1m40s p95 2m10s |"), line)
        line = stats.short_lines([answer("vm1", ended=2)], "7d", "team")[1][1]
        self.assertEqual(line, "wait: p50 - p95 - | prep p50 - | run p50 -")
        self.assertEqual([stats.duration(value) for value in (0, 252, 100, 7500, None)],
                         ["0s", "4m12s", "1m40s", "2h05m", "-"])

    def test_pooled_wait_percentiles_keep_large_exact_counts(self):
        scale = 10 ** 308
        wait = {"n": 20 * scale - 1, "max": 9, "exact": [[2, 19 * scale], [9, scale - 1]], "geometric": []}
        transport = Transport({
            ("u@h1", "stats"): ok(**vm_document(ended=1, wait=wait)),
            ("u@h2", "stats"): ok(**vm_document(ended=1, wait=distribution([9]))),
        })
        polls = stats.poll(vms(transport, 2), NOW - 7 * 86400, "team", False)
        options = stats.parse_args(["--json"], NOW)

        pooled = stats.json_document(polls, options, "team")["pool"]

        self.assertEqual(pooled["wait"], {"n": 20 * scale, "max": 9, "p50": 2, "p95": 2})

    def test_your_projects_are_summed_over_the_vms_before_the_top_two(self):
        polls = [answer("vm1", ended=12, mine=mine(12), projects=projects([("beta", 5), ("gamma", 4), ("alpha", 3)])),
                 answer("vm2", ended=12, mine=mine(12), projects=projects([("delta", 5), ("eps", 4), ("alpha", 3)]))]
        you = stats.short_lines(polls, "7d", "team")[1][3]
        self.assertEqual(you, "you (team): 24 runs 100%, 0 cpu·h; top projects (of 24 confirmed): alpha 25%, beta 21%, "
                              "others 54%")

    def test_a_vm_that_cut_its_projects_makes_the_shares_approximate_and_its_rest_goes_to_others(self):
        polls = [answer("vm1", ended=3, mine=mine(3), projects=projects([("a", 3)])),
                 answer("vm2", ended=100, mine=mine(100), projects=projects([("a", 40)], rest=60, truncated=True))]
        you = stats.short_lines(polls, "7d", "team")[1][3]
        self.assertTrue(you.endswith("; top projects (of 103 confirmed): a ~42%, others ~58%"), you)

    def test_your_repositories_follow_the_projects_as_shares_of_the_confirmed_grants_and_an_older_vm_adds_none(self):
        one, two = "https://git.example.org/one.git", "git.example.org:team/two.git"
        polls = [answer("vm1", ended=10, mine=mine(10), projects=projects([("demo", 10)]),
                        repositories={"items": [{"repository": one, "grants": 5}, {"repository": two, "grants": 3},
                                                {"repository": "c", "grants": 1}], "rest": 0, "truncated": False}),
                 answer("vm2", ended=10, mine=mine(10), projects=projects([("demo", 10)]))]  # a server before them
        you = stats.short_lines(polls, "7d", "team")[1][3]
        self.assertEqual(you, "you (team): 20 runs 100%, 0 cpu·h; top projects (of 20 confirmed): demo 100%; "
                              + "top repositories: %s 25%%, %s 15%%, others 5%%" % (one, two))
        cut = {"items": [{"repository": one, "grants": 4}], "rest": 6, "truncated": True}
        you = stats.short_lines([answer("vm1", ended=10, mine=mine(10), projects=projects([("demo", 10)]),
                                        repositories=cut)], "7d", "team")[1][3]
        self.assertTrue(you.endswith("; top repositories: %s ~40%%, others ~60%%" % one), you)
        self.assertEqual(len(stats.short_lines(polls, "7d", "team")[1]), 4)
        you = stats.short_lines([polls[1]], "7d", "team")[1][3]
        self.assertEqual(you, "you (team): 10 runs 100%, 0 cpu·h; top projects (of 10 confirmed): demo 100%")

    def test_without_a_confirmed_grant_there_is_no_tail_and_an_inferred_project_is_never_named(self):
        you = stats.short_lines([answer("vm1", ended=10, mine=mine(0, 5, 0.3))], "7d", "team")[1][3]
        self.assertEqual(you, "you (team): 5 runs 50%, 0.3 cpu·h")
        you = stats.short_lines([answer("vm1", ended=10, mine=mine(2, 8, 12.4), projects=projects([("mine", 2)]))],
                                "7d", "team")[1][3]
        self.assertEqual(you, "you (team): 10 runs 100%, 12 cpu·h; top projects (of 2 confirmed): mine 100%")

    def test_your_line_counts_only_the_answers_for_the_base_of_this_machine(self):
        by_base = {"team": vm_document(ended=10, mine=mine(2, 0, 1), projects=projects([("ours", 2)])),
                   "team/codex=x": vm_document(ended=10, mine=mine(7, 0, 9), projects=projects([("theirs", 7)]))}

        def reply(argv, timeout):
            return ok(**by_base[argv[argv.index("--base") + 1]])

        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        config = Config(["u@h1"], ROOT, None, None, home, [], None, "f.toml", run_owner="team")
        transport = Transport({("u@h1", "stats"): reply})
        polls = stats.ask_pool(config, transport, stats.parse_args([], NOW))
        you = stats.short_lines(polls, "7d", config.owner_base)[1][3]
        self.assertEqual(you, "you (team): 2 runs 20%, 1 cpu·h; top projects (of 2 confirmed): ours 100%")

    def test_the_line_shows_the_base_never_an_owner_with_its_session_nor_another_owner(self):
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        config = Config(["u@h1"], ROOT, None, None, home, [], None, "f.toml", run_owner="team")
        transport = Transport({("u@h1", "stats"): ok(**vm_document(ended=4, mine=mine(1), projects=projects([("p", 1)])))})
        with mock.patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "s1"}):
            self.assertNotEqual(config.owner, config.owner_base)
            _, lines = stats.short_lines(stats.ask_pool(config, transport, stats.parse_args([], NOW)), "7d",
                                         config.owner_base)
        text = "\n".join(lines)
        self.assertIn("you (team): 1 runs", text)
        self.assertNotIn(config.owner, text)
        self.assertNotIn("claude=", text)

    def test_short_output_breaks_repository_count_ties_by_name(self):
        repositories = {"items": [{"repository": "zulu", "grants": 2},
                                  {"repository": "beta", "grants": 2},
                                  {"repository": "alpha", "grants": 2}],
                        "rest": 0, "truncated": False}
        polls = [answer("vm1", ended=6, mine=mine(6), repositories=repositories)]

        code, out, err = stats.output(polls, stats.parse_args([], NOW), "team")

        self.assertEqual((code, err), (0, []))
        self.assertTrue(any("alpha 33%, beta 33%, others 33%" in line for line in out))
        self.assertTrue(all("zulu" not in line for line in out))

    def test_exit_codes_and_marks(self):
        empty = answer("vm1")
        self.assertEqual(stats.short_lines([empty], "7d", "team"),
                         (0, ["pool 7d: 0 runs", "wait: -", "verdicts: -", "you (team): -"]))
        code, lines = stats.short_lines([answer("vm1", live=3)], "7d", "team")
        self.assertEqual((code, lines[0]), (0, "pool 7d: 0 runs  now: 3 running"))
        for other, mark in ((stats.Poll("vm2", stats.UNREACHABLE), "vm2 unreachable"),
                            (stats.Poll("vm2", stats.FAILED, "internal_error"), "vm2: stats failed (internal_error)"),
                            (stats.Poll("vm2", stats.CORRUPT), "vm2: state corrupt, admission closed")):
            with self.subTest(mark=mark):
                code, lines = stats.short_lines([TWO_VMS[0], other], "7d", "team")
                self.assertEqual((code, lines[-1]), (0, mark))
        self.assertEqual(stats.short_lines([empty, stats.Poll("vm2", stats.TOO_OLD), stats.Poll("vm3", stats.TOO_OLD)],
                                           "7d", "team"),
                         (0, ["pool 7d: 0 runs", "wait: -", "verdicts: -", "you (team): -",
                              "vm2: server too old for stats, update it; vm3: server too old for stats, update it"]))
        nothing = {
            "three old": [stats.Poll("vm%d" % i, stats.TOO_OLD) for i in (1, 2, 3)],
            "three failed": [stats.Poll("vm%d" % i, stats.FAILED, "internal_error") for i in (1, 2, 3)],
            "three unreachable": [stats.Poll("vm%d" % i, stats.UNREACHABLE) for i in (1, 2, 3)],
            "one corrupt": [stats.Poll("vm1", stats.CORRUPT)],
            "a mix": [stats.Poll("vm1", stats.UNREACHABLE), stats.Poll("vm2", stats.TOO_OLD),
                      stats.Poll("vm3", stats.FAILED, "bad_reply"), stats.Poll("vm4", stats.CORRUPT)],
        }
        for name, polls in nothing.items():
            with self.subTest(case=name):
                code, lines = stats.short_lines(polls, "7d", "team")
                self.assertEqual((code, len(lines)), (2, 1))
                self.assertTrue(lines[0].endswith("; ".join(stats.marks(polls))), lines)
                for result in polls:
                    self.assertIn(result.label, lines[0])

    def test_marks_of_a_valid_answer_whose_coverage_is_short(self):
        coverage = vm_document()["coverage"]
        cases = (({"incomplete": [{"month": "2026-11", "source": "history", "reason": "unreadable"}]},
                  "vm1: history incomplete"),
                 ({"data_since": "2026-12-03T10:00:00Z"}, "vm1: data since 2026-12-03"))
        for change, mark in cases:
            with self.subTest(mark=mark):
                _, lines = stats.short_lines([answer("vm1", coverage=dict(coverage, **change))], "7d", "team")
                self.assertEqual(lines[-1], mark)
        _, lines = stats.short_lines([answer("vm1")], "7d", "team")
        self.assertEqual(len(lines), 4)  # a covered window without grants: no mark

    def test_a_document_the_server_wrote_after_an_infrastructure_failure_prints_a_nonzero_infra(self):
        raw = (FIXTURES / "infra-vm.json").read_bytes()
        transport = Transport({("u@h1", "stats"): (0, raw, b"")})
        [result] = stats.poll(vms(transport, 1), NOW, "alice", False)
        self.assertEqual(result.status, stats.VALID)
        _, lines = stats.short_lines([result], "7d", "alice")
        self.assertTrue(lines[2].startswith("verdicts: INFRA 100% "), lines)

    def test_two_different_answers_keep_n_max_and_each_vms_refusals(self):
        polls = [answer("vm1", ended=3, wait=distribution([1, 5, 40]),
                        refusals=[{"refusal": "transient_shortage", "count": 2}, {"refusal": "draining", "count": 1}]),
                 answer("vm2", ended=5, wait=distribution([2, 3, 30, 90, 125]),
                        refusals=[{"refusal": "exceeds_static_cap", "count": 4},
                                  {"refusal": "measurement_boundary", "count": 3}])]
        total = stats.pool(polls)
        self.assertEqual((total["wait"]["n"], total["wait"]["max"]), (8, 125))
        self.assertEqual(total["refusals"]["by_vm"], {"vm1": {"transient_shortage": 2, "draining": 1},
                                                      "vm2": {"exceeds_static_cap": 4, "measurement_boundary": 3}})
        self.assertEqual(total["refusals"]["total"], {"transient_shortage": 2, "exceeds_static_cap": 4,
                                                      "measurement_boundary": 3, "draining": 1})
        # the same two answers through --json: the output object holds the pool's and each VM's exact numbers
        code, out, _ = stats.output(polls, stats.parse_args(["--json"], NOW), "team")
        document = json.loads("\n".join(out))
        self.assertEqual(code, 0)
        self.assertEqual((document["pool"]["ended"], document["pool"]["wait"]["n"], document["pool"]["wait"]["max"]),
                         (8, 8, 125))
        self.assertEqual(document["pool"]["vms"], [
            {"label": "vm1", "ended": {"numerator": 3, "denominator": 8}},
            {"label": "vm2", "ended": {"numerator": 5, "denominator": 8}}])
        self.assertEqual(document["pool"]["refusals"], {
            "by_vm": [{"label": "vm1", "refusals": [{"refusal": "draining", "count": 1},
                                                    {"refusal": "transient_shortage", "count": 2}]},
                      {"label": "vm2", "refusals": [{"refusal": "exceeds_static_cap", "count": 4},
                                                    {"refusal": "measurement_boundary", "count": 3}]}],
            "total": [{"refusal": "draining", "count": 1}, {"refusal": "exceeds_static_cap", "count": 4},
                      {"refusal": "measurement_boundary", "count": 3}, {"refusal": "transient_shortage", "count": 2}]})
        self.assertEqual([(entry["label"], entry["ended"], entry["wait"]["n"], entry["wait"]["max"])
                          for entry in document["by_vm"]], [("vm1", 3, 3, 40), ("vm2", 5, 5, 125)])
        self.assertEqual([entry["refusals"]["total"] for entry in document["by_vm"]], [
            [{"refusal": "draining", "count": 1}, {"refusal": "transient_shortage", "count": 2}],
            [{"refusal": "exceeds_static_cap", "count": 4}, {"refusal": "measurement_boundary", "count": 3}]])


# ---- --json and --full -------------------------------------------------------------------------------------

def cell(no_outcome=0, other_labels=None, **counts):
    return {"verdicts": verdicts(**counts), "other_labels": other_labels or {}, "no_outcome": no_outcome}


def grant_record(grant_id, ended_at, verdict=None, waited=None, **facts):
    record = {"grant_id": grant_id, "owner": "team/claude=s1", "base": "team", "belonging": "confirmed",
              "project": "demo", "run_kind": "unit", "cpu": 2, "memory_mib": 2048, "disk_mib": 1024,
              "acquired_at": "2026-12-01T10:00:00Z", "started": True, "started_at": "2026-12-01T10:00:20Z",
              "finished_at": "2026-12-01T10:02:00Z", "ended_at": ended_at, "end": "released", "exit_code": 0,
              "oom": False, "oom_total": 0, "cleanup_pending": False, "broker_refusals": 0,
              "broker_refusals_incomplete": False, "preparation_seconds": {"pull": 3},
              "outcome": None if verdict is None else {"at": ended_at, "oseq": 1, "verdict": verdict,
                                                       "waited_seconds": waited, "base": "team", "passed": 4,
                                                       "failed": 1, "skipped": 0, "other": 0}}
    record.update(facts)
    return record


def full_document(**overrides):
    document = vm_document(
        days=[], verdicts_by_project=[], verdicts_by_kind=[], expired_by_project=[], expired_by_kind=[],
        usage={"by_base": [], "by_project": [], "by_kind": []}, refusals=[],
        broker_refusals={"count": 0, "incomplete": False}, grants=[])
    document.update(overrides)
    return document


VM1_FULL = full_document(
    ended=2, with_outcome=1, verdicts=verdicts(infra=1), oom=1, mine=mine(1, 0, 0.5),
    projects=projects([("demo", 1)]), wait=distribution([30]),
    days=[{"day": "2026-12-01", "grants": 2}],
    verdicts_by_project=[{"project": "demo", "started": cell(no_outcome=1), "not_started": cell(infra=1)}],
    verdicts_by_kind=[{"run_kind": "unit", "started": cell(no_outcome=1), "not_started": cell(infra=1)}],
    expired_by_project=[{"project": "demo", "activation": 0, "lease": 1}],
    expired_by_kind=[{"run_kind": "unit", "activation": 0, "lease": 1}],
    usage={"by_base": [{"base": "team", "belonging": "confirmed", "cpu_hours": 0.5, "gib_hours": 0.5},
                       {"base": None, "belonging": "unknown", "cpu_hours": 2, "gib_hours": 1}],
           "by_project": [{"project": "demo", "cpu_hours": 2.5, "gib_hours": 1.5}],
           "by_kind": [{"run_kind": "unit", "cpu_hours": 2.5, "gib_hours": 1.5}]},
    refusals=[{"refusal": "transient_shortage", "count": 2}], broker_refusals={"count": 3, "incomplete": True},
    peaks={"cpu": 20, "memory_mib": 8192, "disk_mib": 2048, "grants": 5},
    grants=[grant_record("g-late", "2026-12-02T09:00:00Z", "INFRASTRUCTURE FAILURE", 30, started=False,
                         started_at=None, finished_at=None),
            grant_record("g-help", "2026-12-02T09:30:00Z", end="expired:lease")])
VM2_FULL = full_document(
    ended=1, with_outcome=1, verdicts=verdicts(failed=1), mine=mine(0, 1, 1),
    days=[{"day": "2026-11-10", "grants": 1}],
    verdicts_by_project=[{"project": "demo", "started": cell(failed=1), "not_started": cell()}],
    verdicts_by_kind=[{"run_kind": "unit", "started": cell(failed=1), "not_started": cell()}],
    usage={"by_base": [{"base": "team", "belonging": "inferred", "cpu_hours": 1, "gib_hours": 2}],
           "by_project": [{"project": "demo", "cpu_hours": 1, "gib_hours": 2}],
           "by_kind": [{"run_kind": "unit", "cpu_hours": 1, "gib_hours": 2}]},
    refusals=[{"refusal": "exceeds_static_cap", "count": 4}],
    coverage=dict(vm_document()["coverage"], data_since="2026-11-03T00:00:00Z",
                  refusals={"since": "2026-11-20T00:00:00Z", "incomplete_months": ["2026-11"]}),
    grants=[grant_record("g-old", "2026-11-10T08:00:00Z", "FAILED", 65, oom=True, oom_total=1,
                         cleanup_pending=True, exit_code=137)])


def counters_only(record, **counts):
    """`record` with an outcome that has only the named test counters (the others unknown)."""
    outcome = dict(record["outcome"], passed=None, failed=None, skipped=None, other=None)
    outcome.update(counts)
    return dict(record, outcome=outcome)


# Two answers that reach every branch of the aggregates and of --full: rows of one name on both VMs, a missing name,
# keys a row leaves out, an other label, a tie of the end, each test counter alone, sums that need their rounding.
WINDOW_SINCE = "2026-12-01T13:30:15Z"
BETA = "https://git.example.org/beta.git"  # a repository, as a current server names it
RICH_A = full_document(
    ended=3, live=1, with_outcome=2, verdicts=verdicts(infra=1, other=1), oom=1,
    expired={"activation": 1, "lease": 0}, mine=mine(2, 0, 0.100001), projects=projects([("beta", 1), ("alpha", 1)]),
    repositories={"items": [{"repository": BETA, "grants": 2}], "rest": 0, "truncated": False},
    wait=distribution([2] * 10), preparation=distribution([3, 3]), run=distribution([10]),
    capacity={"cpu": 14.0, "memory_mib": 61440, "disk_mib": 100000},
    peaks={"cpu": 2.12345, "memory_mib": 4096, "disk_mib": 2048, "grants": 3},
    coverage=dict(vm_document()["coverage"], refusals={"since": WINDOW_SINCE, "incomplete_months": ["2026-11", "2026-12"]}),
    days=[{"day": "2026-12-02", "grants": 2}, {"day": "2026-12-03", "grants": 1}],
    verdicts_by_project=[
        {"project": "beta", "started": cell(infra=1, other_labels={"WEIRD": 1}),
         "not_started": {"verdicts": verdicts(), "other_labels": {"WEIRD": 1}}},
        {"project": None, "started": cell(no_outcome=1), "not_started": cell()}],
    verdicts_by_repository=[
        {"repository": BETA, "started": cell(infra=1, other_labels={"WEIRD": 1}), "not_started": cell()},
        {"repository": None, "started": cell(no_outcome=1), "not_started": cell(other_labels={"WEIRD": 1})}],
    verdicts_by_kind=[{"run_kind": "unit", "started": cell(infra=1, other=1, no_outcome=1, other_labels={"WEIRD": 1}),
                       "not_started": cell()}],
    expired_by_project=[{"project": "beta", "activation": 1, "lease": 0}],
    expired_by_repository=[{"repository": None, "activation": 1, "lease": 0}],
    expired_by_kind=[{"run_kind": "unit", "activation": 1, "lease": 0}],
    usage={"by_base": [{"base": "team", "belonging": "inferred", "cpu_hours": 1, "gib_hours": 1},
                       {"base": "team", "belonging": "confirmed", "cpu_hours": 0.100001, "gib_hours": 0.1},
                       {"base": "alpha", "belonging": "inferred", "cpu_hours": 10.5, "gib_hours": 2}],
           "by_project": [{"project": "beta", "cpu_hours": 1, "gib_hours": 1},
                          {"project": "alpha", "cpu_hours": 9, "gib_hours": 1.5}],
           "by_repository": [{"repository": BETA, "cpu_hours": 10, "gib_hours": 2},
                             {"repository": None, "cpu_hours": 0.5, "gib_hours": 0.5}],
           "by_kind": [{"run_kind": "unit", "cpu_hours": 10.5, "gib_hours": 2.5}]},
    refusals=[{"refusal": "transient_shortage", "count": 1}, {"refusal": "transient_shortage", "count": 2}],
    broker_refusals={"count": 2, "incomplete": False},
    grants=[counters_only(grant_record("g-b", "2026-12-03T10:00:00Z", "GREEN", 0), passed=1),
            counters_only(grant_record("g-a", "2026-12-03T10:00:00Z", "FAILED", 3600, exit_code=1, oom=True,
                                       cleanup_pending=True, repository=BETA), failed=2),
            grant_record("g-c", None, end=None, oom=None, cleanup_pending=None, cpu=0.5, exit_code=None, project=None,
                         run_kind=None, started_at=None, finished_at=None)])
RICH_B = full_document(
    ended=2, live=0, with_outcome=2, verdicts=verdicts(failed=1, green=1), mine=mine(3, 0, 0.2),
    projects=projects([("gamma", 3)]), wait=distribution([2] * 9 + [50]), preparation=distribution([30]),
    run=distribution([100, 10]), peaks={"cpu": 16, "memory_mib": 8192, "disk_mib": 4096, "grants": 2},
    coverage=dict(vm_document()["coverage"], refusals={"since": None, "incomplete_months": []}),
    days=[{"day": "2026-12-02", "grants": 1}],
    verdicts_by_project=[{"project": "beta", "started": cell(failed=1, other_labels={"WEIRD": 2}), "not_started": cell()},
                         {"project": "alpha", "started": cell(green=1), "not_started": cell()}],
    verdicts_by_kind=[{"run_kind": "e2e", "started": cell(failed=1, green=1), "not_started": cell()}],
    expired_by_project=[{"project": "beta", "activation": 0, "lease": 2}, {"project": "alpha", "lease": 1}],
    expired_by_kind=[{"run_kind": None, "activation": 0, "lease": 1}],
    usage={"by_base": [{"base": "team", "belonging": "confirmed", "cpu_hours": 0.2},
                       {"base": None, "belonging": "unknown", "cpu_hours": 2, "gib_hours": 1},
                       {"base": "alpha", "belonging": "inferred", "gib_hours": 1}],
           "by_project": [{"project": "проект", "cpu_hours": 1, "gib_hours": 1},
                          {"project": None, "cpu_hours": 0.5, "gib_hours": 0.5}],
           "by_kind": [{"run_kind": "e2e", "cpu_hours": 3, "gib_hours": 1.5}]},
    refusals=[{"refusal": "draining", "count": 1}, {"refusal": "transient_shortage", "count": 4}],
    grants=[counters_only(grant_record("g-d", "2026-12-02T08:00:00Z", "INFRASTRUCTURE FAILURE", 60, started=False,
                                       started_at=None, finished_at=None, project="проект"), skipped=3),
            counters_only(grant_record("g-e", "2026-12-04T00:00:00Z", "WEIRD", 59, base=None, belonging="unknown"),
                          other=4)])
del RICH_B["broker_refusals"]  # a document without it counts no refusal of the broker
# RICH_B is of a server before the repositories: no part of them, no repository of a grant
RICH_POLLS = [stats.Poll("vm0", stats.UNREACHABLE), stats.Poll("vm1", stats.VALID, document=RICH_A),
              stats.Poll("vm2", stats.VALID, document=RICH_B), stats.Poll("vm3", stats.TOO_OLD)]


class FullAndJsonTest(unittest.TestCase):
    """`--json` and `--full` (US-2, US-6, FR-001, FR-007, SC-004, SC-008, SC-010, SC-011, SC-019)."""

    POLLS = [stats.Poll("vm1", stats.VALID, document=VM1_FULL), stats.Poll("vm2", stats.VALID, document=VM2_FULL),
             stats.Poll("vm3", stats.UNREACHABLE)]

    def test_out_of_range_capacity_and_peaks_keep_the_vm_and_other_measurements(self):
        large = 10 ** 400
        limit = int(sys.float_info.max)
        for value, shown_capacity, shown_peak in ((large, "-", "-"), (limit, str(-limit), str(limit))):
            with self.subTest(value=value):
                document = full_document(ended=2, with_outcome=2, verdicts=verdicts(green=2),
                                         capacity={"cpu": -value, "memory_mib": 61440, "disk_mib": 100000},
                                         peaks={"cpu": 3, "memory_mib": value, "disk_mib": 1024, "grants": 2})
                transport = Transport({("u@h1", "stats"): ok(**document)})
                polls = stats.poll(vms(transport, 1), NOW - 86400, "team", True)

                code, out, err = stats.output(polls, stats.parse_args(["--full"], NOW), "team")
                self.assertEqual((code, err), (0, []))
                lines_by_resource = {line.split(":")[0].strip(): line.strip() for line in out}
                self.assertTrue(lines_by_resource["cpu"].startswith("cpu: capacity %s, peak requested 3 " % shown_capacity))
                self.assertTrue(lines_by_resource["memory"].startswith(
                    "memory: capacity 61440 MiB, peak requested %s MiB " % shown_peak))
                self.assertIn("pool 7d: 2 runs  vm1 100%  now: 0 running", out)

                code, out, err = stats.output(polls, stats.parse_args(["--json"], NOW), "team")
                self.assertEqual((code, err), (0, []))
                vm = json.loads(out[0])["vms"][0]
                self.assertEqual((vm["capacity"]["cpu"], vm["peaks"]["memory_mib"]), (-value, value))

    def test_out_of_range_pool_counts_leave_other_counts_and_shares_available(self):
        limit = sys.int_info.str_digits_check_threshold
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(limit)
        large = 6 * 10 ** (limit - 1)
        document = full_document(ended=large, live=1, mine=mine(large, 0, 1.5),
                                 repositories={
                                     "items": [{"repository": "alpha", "grants": large // 2},
                                               {"repository": "café", "grants": large // 4}],
                                     "rest": large // 4, "truncated": True,
                                 },
                                 days=[{"day": "2026-12-01", "grants": large}])
        transport = Transport({("u@h1", "stats"): ok(**document), ("u@h2", "stats"): ok(**document)})
        polls = stats.poll(vms(transport, 2), NOW - 86400, "team", True)

        for switches in ([], ["--full"], ["--json"]):
            with self.subTest(switches=switches):
                code, out, err = stats.output(polls, stats.parse_args(switches, NOW), "team")
                self.assertEqual((code, err), (0, []))
                if switches == ["--json"]:
                    result = json.loads(out[0])
                    self.assertIn("café", out[0])
                    self.assertEqual(list(result), sorted(result))
                    self.assertEqual(list(result["pool"]), sorted(result["pool"]))
                    self.assertIsNone(result["pool"]["ended"])
                    self.assertEqual(result["pool"]["live"], 2)
                    self.assertEqual(result["pool"]["vms"][0]["ended"],
                                     {"numerator": large, "denominator": None})
                    self.assertEqual(result["pool"]["days"], [{"day": "2026-12-01", "grants": None}])
                    self.assertEqual(result["pool"]["mine"]["cpu_hours"], 3)
                    self.assertEqual([vm["ended"] for vm in result["by_vm"]], [large, large])
                else:
                    self.assertIn("pool 7d: - runs  vm1 50% vm2 50%  now: 2 running", out)
                    self.assertIn("you (team): - runs 100%, 3 cpu·h; top projects (of - confirmed): others 100%; "
                                  "top repositories: alpha ~50%, café ~25%, others ~25%", out)
                    if switches:
                        self.assertIn("grants a day: 2026-12-01 -", out)
                        self.assertIn("your repositories (of - confirmed): alpha ~50%, café ~25%, others ~25%", out)

    def test_out_of_range_pool_caller_hours_keep_counts_and_per_vm_hours(self):
        polls = [answer("vm1", ended=4, mine=mine(confirmed=2, cpu_hours=1e308)),
                 answer("vm2", ended=3, mine=mine(inferred=1, cpu_hours=1e308))]

        for args in ([], ["--full"], ["--json"]):
            with self.subTest(args=args):
                code, out, err = stats.output(polls, stats.parse_args(args, NOW), "team")
                self.assertEqual((code, err), (0, []))
                if args == ["--json"]:
                    document = json.loads(out[0])
                    mine_total = document["pool"]["mine"]
                    self.assertEqual((mine_total["confirmed"], mine_total["inferred"]), (2, 1))
                    self.assertIsNone(mine_total["cpu_hours"])
                    self.assertEqual([vm["mine"]["cpu_hours"] for vm in document["by_vm"]], [1e308, 1e308])
                else:
                    self.assertTrue(any(line.startswith("you (team): 3 runs 43%, - cpu·h") for line in out))

    def test_pool_caller_hours_are_rounded_to_six_decimals(self):
        polls = [answer("vm1", ended=1, mine=mine(cpu_hours=1_000_000_000.000001)),
                 answer("vm2", ended=1, mine=mine(cpu_hours=0.000001))]

        document = stats.json_document(polls, stats.parse_args(["--json"], NOW), "team")

        self.assertEqual(document["pool"]["mine"]["cpu_hours"], 1_000_000_000.000002)

    def test_json_is_one_object_of_format_1_with_every_part_of_us_2(self):
        for argv in (["--json", "--since", "30d"], ["--full", "--json", "--since", "30d"]):
            with self.subTest(argv=argv):
                code, out, err = stats.output(self.POLLS, stats.parse_args(argv, NOW), "team")
                self.assertEqual((code, err, len(out)), (0, [], 1))
                document = json.loads(out[0])
                self.assertEqual(document["format"], 1)
                self.assertEqual(document["window"], {"period": "30d", "since": "2026-11-08T13:30:15Z"})
                self.assertEqual([(vm["label"], vm["outcome"], vm["code"]) for vm in document["vms"]],
                                 [("vm1", "valid", None), ("vm2", "valid", None), ("vm3", "unreachable", None)])
                vm1 = document["vms"][0]
                self.assertEqual((vm1["capacity"], vm1["peaks"]["grants"]), (VM1_FULL["capacity"], 5))
                self.assertIsNone(document["vms"][2]["capacity"])
                self.assertEqual(vm1["coverage"], VM1_FULL["coverage"])
                # the grants of every VM in the order of their end, with all of FR-001
                self.assertEqual([(g["vm"], g["grant_id"]) for g in document["grants"]],
                                 [("vm2", "g-old"), ("vm1", "g-late"), ("vm1", "g-help")])
                for key in ("owner", "base", "belonging", "project", "run_kind", "cpu", "memory_mib", "disk_mib",
                            "acquired_at", "started_at", "finished_at", "ended_at", "end", "exit_code", "oom",
                            "cleanup_pending", "outcome"):
                    self.assertIn(key, document["grants"][0])
                pool = document["pool"]
                self.assertEqual((pool["ended"], pool["with_outcome"]), (3, 2))
                self.assertEqual(pool["verdicts"]["infra"], {"numerator": 1, "denominator": 2})
                self.assertEqual(pool["no_verdict"], {"numerator": 1, "denominator": 3})
                self.assertEqual(pool["oom"], {"numerator": 1, "denominator": 3})
                self.assertEqual(pool["vms"], [{"label": "vm1", "ended": {"numerator": 2, "denominator": 3}},
                                               {"label": "vm2", "ended": {"numerator": 1, "denominator": 3}}])
                self.assertEqual(pool["wait"], {"n": 1, "max": 30, "p50": 30, "p95": 30})
                self.assertEqual(pool["preparation"], {"n": 0, "max": None, "p50": None, "p95": None})
                self.assertEqual(pool["days"], [{"day": "2026-11-10", "grants": 1}, {"day": "2026-12-01", "grants": 2}])
                [demo] = pool["verdicts_by_project"]
                self.assertEqual((demo["project"], demo["not_started"]["verdicts"]["infra"],
                                  demo["started"]["verdicts"]["failed"], demo["started"]["no_outcome"]),
                                 ("demo", 1, 1, 1))
                self.assertEqual(pool["verdicts_by_kind"][0]["run_kind"], "unit")
                self.assertEqual(pool["expired_by_project"], [{"project": "demo", "activation": 0, "lease": 1}])
                self.assertEqual(pool["expired_by_kind"], [{"run_kind": "unit", "activation": 0, "lease": 1}])
                self.assertEqual(pool["usage"]["by_base"], [
                    {"base": "team", "belonging": "confirmed", "cpu_hours": 0.5, "gib_hours": 0.5},
                    {"base": "team", "belonging": "inferred", "cpu_hours": 1, "gib_hours": 2},
                    {"base": None, "belonging": "unknown", "cpu_hours": 2, "gib_hours": 1}])
                self.assertEqual(pool["usage"]["by_project"], [{"project": "demo", "cpu_hours": 3.5, "gib_hours": 3.5}])
                self.assertEqual(pool["usage"]["by_kind"], [{"run_kind": "unit", "cpu_hours": 3.5, "gib_hours": 3.5}])
                self.assertEqual(pool["refusals"]["by_vm"], [
                    {"label": "vm1", "refusals": [{"refusal": "transient_shortage", "count": 2}]},
                    {"label": "vm2", "refusals": [{"refusal": "exceeds_static_cap", "count": 4}]}])
                self.assertEqual(pool["broker_refusals"], {"count": 3, "incomplete": True})
                self.assertEqual(pool["mine"]["runs"], {"numerator": 2, "denominator": 3})
                self.assertEqual([entry["label"] for entry in document["by_vm"]], ["vm1", "vm2"])
                self.assertEqual(document["by_vm"][1]["verdicts"]["failed"], {"numerator": 1, "denominator": 1})

    def test_full_prints_the_polls_the_capacity_notes_the_aggregates_and_a_line_per_grant(self):
        code, out, err = stats.output(self.POLLS, stats.parse_args(["--full", "--since", "30d"], NOW), "team")
        self.assertEqual((code, err), (0, []))
        text = "\n".join(out)
        for vm in ("vm1", "vm2"):
            index = out.index(next(line for line in out if line.startswith(vm + ": answered")))
            self.assertEqual([line.split(":")[0].strip() for line in out[index + 1:index + 4]],
                             ["cpu", "memory", "disk"])
        self.assertIn("  cpu: capacity 14, peak requested 20 (admission counts the measured load and, after a grant's "
                      "start window, holds only its cpu_floor)", out)
        self.assertIn("memory: capacity 61440 MiB, peak requested 8192 MiB (after a grant's start window", text)
        self.assertIn("disk: capacity 100000 MiB, peak requested 2048 MiB (admission holds only the part", text)
        self.assertIn("vm3 unreachable", out)
        self.assertIn("  vm2: data since 2026-11-03", out)
        # SC-019: an image that failed to come is among the project's grants that did not start
        self.assertIn("  demo: started: FAILED 1, no verdict 1; not started: INFRA 1", out)
        self.assertIn("expired by project: demo activation 0 lease 1", out)
        self.assertIn("refusals: vm1 transient_shortage 2; vm2 exceeds_static_cap 4 (partial: months incomplete 2026-11)",
                      out)
        self.assertIn("broker refusals: 3 (incomplete)", out)
        grants = [line for line in out if re.match(r"\d{4}-\d{2}-\d{2}T\S+ vm\d ", line)]
        self.assertEqual([line.split()[2] for line in grants], ["g-old", "g-late", "g-help"])
        # SC-008: a grant of four weeks ago with its verdict, its wait and what was learnt of it later
        old = grants[0]
        for part in ("verdict FAILED", "waited 1m05s", "oom yes", "cleanup pending yes", "exit 137", "tests 4/1/0/0",
                     "owner team/claude=s1", "base team (confirmed)"):
            self.assertIn(part, old)
        self.assertIn("end expired:lease", grants[2])
        self.assertIn("verdict - waited - tests -", grants[2])

    def test_a_verdict_bucket_of_a_newer_server_is_summed_over_the_vms_and_printed_by_its_name(self):
        def newer(count):
            counts = dict(verdicts(green=1), future_bucket=count)
            row = {"project": "beta", "started": dict(cell(), verdicts=counts), "not_started": cell()}
            return full_document(ended=1 + count, with_outcome=1 + count, verdicts=counts, verdicts_by_project=[row])

        polls = [stats.Poll("vm1", stats.VALID, document=newer(1)), stats.Poll("vm2", stats.VALID, document=newer(2))]
        code, out, err = stats.output(polls, stats.parse_args(["--full", "--since", "7d"], NOW), "team")
        self.assertEqual((code, err), (0, []))
        self.assertIn("  beta: started: GREEN 2, future_bucket 3; not started: -", out)
        code, out, err = stats.output(polls, stats.parse_args(["--json", "--since", "7d"], NOW), "team")
        self.assertEqual((code, err), (0, []))
        pool = json.loads(out[0])["pool"]
        self.assertEqual(pool["verdicts_by_project"][0]["started"]["verdicts"], dict(verdicts(green=2), future_bucket=3))
        self.assertEqual(sorted(pool["verdicts"]), sorted(PROTOCOL_BUCKETS))  # the shares: the known buckets only
        code, out, err = stats.output(polls, stats.parse_args(["--since", "7d"], NOW), "team")
        self.assertEqual((code, err), (0, []))
        self.assertIn("verdicts: INFRA 0% TIMEOUT 0% CANCELLED 0% OOM 0% expired 0%", out)

    def test_json_holds_exactly_the_pool_of_two_answers_that_reach_every_branch(self):
        code, out, err = stats.output(RICH_POLLS, stats.parse_args(["--json", "--since", "7d"], NOW), "team")
        self.assertEqual((code, err), (0, []))
        half = {"numerator": 1, "denominator": 4}
        none_of = {"numerator": 0, "denominator": 4}
        pool = {
            "ended": 5, "live": 1, "with_outcome": 4,
            "vms": [{"label": "vm1", "ended": {"numerator": 3, "denominator": 5}},
                    {"label": "vm2", "ended": {"numerator": 2, "denominator": 5}}],
            "verdicts": {"infra": half, "timeout": none_of, "cancelled": none_of, "green": half, "failed": half,
                         "configuration": none_of, "not_green": none_of, "baseline_not_confirmed": none_of,
                         "other": half},
            "no_verdict": {"numerator": 1, "denominator": 5}, "oom": {"numerator": 1, "denominator": 5},
            "expired": {"activation": {"numerator": 1, "denominator": 5}, "lease": {"numerator": 0, "denominator": 5}},
            "wait": {"n": 20, "max": 50, "p50": 2, "p95": 2},
            "preparation": {"n": 3, "max": 30, "p50": 3, "p95": 30},
            "run": {"n": 3, "max": 100, "p50": 10, "p95": 100},
            "mine": {"confirmed": 5, "inferred": 0, "cpu_hours": 0.300001, "runs": {"numerator": 5, "denominator": 5},
                     "projects": [{"project": "gamma", "grants": {"numerator": 3, "denominator": 5}},
                                  {"project": "alpha", "grants": {"numerator": 1, "denominator": 5}},
                                  {"project": "beta", "grants": {"numerator": 1, "denominator": 5}}],
                     "projects_rest": {"numerator": 0, "denominator": 5}, "projects_approximate": False,
                     "repositories": [{"repository": BETA, "grants": {"numerator": 2, "denominator": 5}}],
                     "repositories_rest": {"numerator": 0, "denominator": 5}, "repositories_approximate": False},
            "days": [{"day": "2026-12-02", "grants": 3}, {"day": "2026-12-03", "grants": 1}],
            "verdicts_by_project": [
                {"project": "alpha", "started": cell(green=1), "not_started": cell()},
                {"project": "beta", "started": cell(infra=1, failed=1, other_labels={"WEIRD": 3}),
                 "not_started": cell(other_labels={"WEIRD": 1})},
                {"project": None, "started": cell(no_outcome=1), "not_started": cell()}],
            "verdicts_by_repository": [
                {"repository": BETA, "started": cell(infra=1, other_labels={"WEIRD": 1}), "not_started": cell()},
                {"repository": None, "started": cell(no_outcome=1), "not_started": cell(other_labels={"WEIRD": 1})}],
            "verdicts_by_kind": [
                {"run_kind": "e2e", "started": cell(failed=1, green=1), "not_started": cell()},
                {"run_kind": "unit", "started": cell(infra=1, other=1, no_outcome=1, other_labels={"WEIRD": 1}),
                 "not_started": cell()}],
            "expired_by_project": [{"project": "alpha", "activation": 0, "lease": 1},
                                   {"project": "beta", "activation": 1, "lease": 2}],
            "expired_by_repository": [{"repository": None, "activation": 1, "lease": 0}],
            "expired_by_kind": [{"run_kind": "unit", "activation": 1, "lease": 0},
                                {"run_kind": None, "activation": 0, "lease": 1}],
            "usage": {"by_base": [{"base": "alpha", "belonging": "inferred", "cpu_hours": 10.5, "gib_hours": 3},
                                  {"base": "team", "belonging": "confirmed", "cpu_hours": 0.300001, "gib_hours": 0.1},
                                  {"base": "team", "belonging": "inferred", "cpu_hours": 1, "gib_hours": 1},
                                  {"base": None, "belonging": "unknown", "cpu_hours": 2, "gib_hours": 1}],
                      "by_project": [{"project": "alpha", "cpu_hours": 9, "gib_hours": 1.5},
                                     {"project": "beta", "cpu_hours": 1, "gib_hours": 1},
                                     {"project": "проект", "cpu_hours": 1, "gib_hours": 1},
                                     {"project": None, "cpu_hours": 0.5, "gib_hours": 0.5}],
                      "by_repository": [{"repository": BETA, "cpu_hours": 10, "gib_hours": 2},
                                        {"repository": None, "cpu_hours": 0.5, "gib_hours": 0.5}],
                      "by_kind": [{"run_kind": "e2e", "cpu_hours": 3, "gib_hours": 1.5},
                                  {"run_kind": "unit", "cpu_hours": 10.5, "gib_hours": 2.5}]},
            "refusals": {"by_vm": [{"label": "vm1", "refusals": [{"refusal": "transient_shortage", "count": 3}]},
                                   {"label": "vm2", "refusals": [{"refusal": "draining", "count": 1},
                                                                 {"refusal": "transient_shortage", "count": 4}]}],
                         "total": [{"refusal": "draining", "count": 1}, {"refusal": "transient_shortage", "count": 7}]},
            "broker_refusals": {"count": 2, "incomplete": False},
        }

        def entry(label, outcome, document=None):
            document = document or {}
            return {"label": label, "outcome": outcome, "code": None, "window": document.get("window"),
                    "capacity": document.get("capacity"), "coverage": document.get("coverage"),
                    "peaks": document.get("peaks"), "ended": document.get("ended"), "live": document.get("live")}

        grants = [dict(RICH_A["grants"][2], vm="vm1"), dict(RICH_B["grants"][0], vm="vm2"),
                  dict(RICH_A["grants"][1], vm="vm1"), dict(RICH_A["grants"][0], vm="vm1"),
                  dict(RICH_B["grants"][1], vm="vm2")]
        expected = {"format": 1, "window": {"period": "7d", "since": WINDOW_SINCE}, "base": "team",
                    "vms": [entry("vm0", "unreachable"), entry("vm1", "valid", RICH_A), entry("vm2", "valid", RICH_B),
                            entry("vm3", "too_old")],
                    "pool": pool, "grants": grants}
        document = json.loads(out[0])
        self.maxDiff = None
        self.assertEqual(sorted(document), sorted(list(expected) + ["by_vm"]))
        self.assertEqual(sorted(document["pool"]), sorted(pool))
        for key in pool:
            with self.subTest(pool=key):
                self.assertEqual(document["pool"][key], pool[key])
        for key in ("format", "window", "base", "vms", "grants"):
            with self.subTest(key=key):
                self.assertEqual(document[key], expected[key])
        self.assertEqual([entry["label"] for entry in document["by_vm"]], ["vm1", "vm2"])
        self.assertEqual(out, [json.dumps(document, ensure_ascii=False, sort_keys=True)])  # keys sorted, UTF-8 as is
        self.assertIn('"project": "проект"', out[0])

    def test_full_prints_exactly_the_pool_of_two_answers_that_reach_every_branch(self):
        code, out, err = stats.output(RICH_POLLS, stats.parse_args(["--full", "--since", "7d"], NOW), "team")
        self.assertEqual((code, err), (0, []))
        cpu, memory, disk = (note for _, _, _, note in (
            ("cpu", "", "", "admission counts the measured load and, after a grant's start window, holds only its "
                            "cpu_floor"),
            ("memory", "", "", "after a grant's start window admission holds its measured memory, not what it requested"),
            ("disk", "", "", "admission holds only the part of a grant's request not yet used")))
        common = "owner team/claude=s1 base team (confirmed) "
        self.assertEqual(out, [
            "progon stats 7d (since 2026-12-01T13:30:15Z), base team",
            "vm0 unreachable",
            "vm1: answered, 3 ended, 1 live; peak 3 grants at once",
            "  cpu: capacity 14, peak requested 2.123 (%s)" % cpu,
            "  memory: capacity 61440 MiB, peak requested 4096 MiB (%s)" % memory,
            "  disk: capacity 100000 MiB, peak requested 2048 MiB (%s)" % disk,
            "vm2: answered, 2 ended, 0 live; peak 2 grants at once",
            "  cpu: capacity 14, peak requested 16 (%s)" % cpu,
            "  memory: capacity 61440 MiB, peak requested 8192 MiB (%s)" % memory,
            "  disk: capacity 100000 MiB, peak requested 4096 MiB (%s)" % disk,
            "vm3: server too old for stats, update it",
            "pool 7d: 5 runs  vm1 60% vm2 40%  now: 1 running",
            "wait: p50 2s p95 2s | prep p50 3s | run p50 10s",
            "verdicts: INFRA 25% TIMEOUT 0% CANCELLED 0% OOM 20% expired 20% (no verdict: 20%)",
            "you (team): 5 runs 100%, 0.3 cpu·h; top projects (of 5 confirmed): gamma 60%, alpha 20%, others 20%; "
            + "top repositories: %s 40%%" % BETA,
            "wait for quota: 20 measured, p50 2s, p95 2s, max 50s",
            "your repositories (of 5 confirmed): %s 40%%" % BETA,
            "grants a day: 2026-12-02 3, 2026-12-03 1",
            "verdicts by project:",
            "  alpha: started: GREEN 1; not started: -",
            "  beta: started: INFRA 1, FAILED 1, WEIRD 3; not started: WEIRD 1",
            "  -: started: no verdict 1; not started: -",
            "verdicts by repository:",
            "  %s: started: INFRA 1, WEIRD 1; not started: -" % BETA,
            "  -: started: no verdict 1; not started: WEIRD 1",
            "verdicts by kind:",
            "  e2e: started: GREEN 1, FAILED 1; not started: -",
            "  unit: started: INFRA 1, WEIRD 1, no verdict 1; not started: -",
            "expired by project: alpha activation 0 lease 1, beta activation 1 lease 2",
            "expired by repository: - activation 1 lease 0",
            "expired by kind: unit activation 1 lease 0, - activation 0 lease 1",
            "OOM: 1",
            "usage by base: alpha (inferred) 10 cpu·h 3 GiB·h, team (confirmed) 0.3 cpu·h 0.1 GiB·h, "
            "team (inferred) 1 cpu·h 1 GiB·h, - (unknown) 2 cpu·h 1 GiB·h",
            "usage by project: alpha 9 cpu·h 1.5 GiB·h, beta 1 cpu·h 1 GiB·h, проект 1 cpu·h 1 GiB·h, - 0.5 cpu·h 0.5 GiB·h",
            "usage by repository: %s 10 cpu·h 2 GiB·h, - 0.5 cpu·h 0.5 GiB·h" % BETA,
            "usage by kind: e2e 3 cpu·h 1.5 GiB·h, unit 10 cpu·h 2.5 GiB·h",
            "refusals: vm1 transient_shortage 3 (partial: months incomplete 2026-11 2026-12); "
            "vm2 draining 1, transient_shortage 4",
            "broker refusals: 2",
            "grants (5):",
            "- vm1 g-c " + common + "project - repository - kind - cpu 0.5 memory 2048 MiB disk 1024 MiB "
            "acquired 2026-12-01T10:00:00Z started - container ended - ended - end unknown exit - oom - "
            "cleanup pending - verdict - waited - tests -",
            "2026-12-02T08:00:00Z vm2 g-d " + common + "project проект repository - kind unit cpu 2 "
            "memory 2048 MiB disk 1024 MiB acquired 2026-12-01T10:00:00Z started - container ended - "
            "ended 2026-12-02T08:00:00Z end released exit 0 "
            "oom no cleanup pending no verdict INFRASTRUCTURE FAILURE waited 1m00s tests -/-/3/-",
            "2026-12-03T10:00:00Z vm1 g-a " + common + "project demo repository " + BETA + " kind unit cpu 2 "
            "memory 2048 MiB disk 1024 MiB acquired 2026-12-01T10:00:00Z started 2026-12-01T10:00:20Z "
            "container ended 2026-12-01T10:02:00Z "
            "ended 2026-12-03T10:00:00Z end released exit 1 oom yes cleanup pending yes verdict FAILED waited 1h00m "
            "tests -/2/-/-",
            "2026-12-03T10:00:00Z vm1 g-b " + common + "project demo repository - kind unit cpu 2 memory 2048 MiB "
            "disk 1024 MiB acquired 2026-12-01T10:00:00Z started 2026-12-01T10:00:20Z "
            "container ended 2026-12-01T10:02:00Z "
            "ended 2026-12-03T10:00:00Z end released exit 0 oom no cleanup pending no verdict GREEN waited 0s "
            "tests 1/-/-/-",
            "2026-12-04T00:00:00Z vm2 g-e owner team/claude=s1 base - (unknown) project demo repository - "
            "kind unit cpu 2 "
            "memory 2048 MiB disk 1024 MiB acquired 2026-12-01T10:00:00Z started 2026-12-01T10:00:20Z "
            "container ended 2026-12-01T10:02:00Z ended 2026-12-04T00:00:00Z end released exit 0 oom no "
            "cleanup pending no verdict WEIRD waited 59s tests -/-/-/4",
        ])

    def test_a_malformed_repository_part_of_a_full_answer_is_left_out_and_the_rest_stands(self):
        good = full_document(
            verdicts_by_repository=[{"repository": "r", "started": cell(infra=1), "not_started": cell()}],
            expired_by_repository=[{"repository": "r", "activation": 0, "lease": 1}],
            usage={"by_base": [], "by_project": [], "by_kind": [],
                   "by_repository": [{"repository": "r", "cpu_hours": 1, "gib_hours": 2}]})
        for part, broken in (("verdicts_by_repository", [None]), ("verdicts_by_repository", [{"repository": 1}]),
                             ("expired_by_repository", [{"repository": "x", "lease": "1"}]),
                             ("expired_by_repository", [{"lease": 4}]),  # no name is not the null name
                             ("expired_by_repository", [{"repository": None, "lease": 4}]),
                             ("verdicts_by_repository", [{"repository": "x", "started": {}, "not_started": cell()}]),
                             ("usage", {"by_base": [], "by_project": [], "by_kind": [],
                                        "by_repository": [{"repository": None}]}),
                             ("usage", {"by_base": [], "by_project": [], "by_kind": [], "by_repository": [7]})):
            with self.subTest(part=part, broken=broken):
                polls = [stats.Poll("vm1", stats.VALID, document=full_document(**{part: broken})),
                         stats.Poll("vm2", stats.VALID, document=good)]
                total = stats.aggregates(polls)
                self.assertEqual([row["repository"] for row in total["verdicts_by_repository"]], ["r"])
                self.assertEqual(total["expired_by_repository"], [{"repository": "r", "activation": 0, "lease": 1}])
                self.assertEqual(total["usage"]["by_repository"], [{"repository": "r", "cpu_hours": 1, "gib_hours": 2}])
                code, out, _ = stats.output(polls, stats.parse_args(["--full"], NOW), "team")
                self.assertEqual(code, 0)
                self.assertIn("usage by repository: r 1 cpu·h 2 GiB·h", out)

    def test_incomplete_repository_verdicts_and_nonfinite_usage_are_left_out_of_both_outputs(self):
        repository = "healthy"
        good = full_document(
            verdicts_by_repository=[{"repository": repository, "started": cell(green=2), "not_started": cell()}],
            usage={"by_repository": [{"repository": repository, "cpu_hours": 3, "gib_hours": 4}]})
        broken_rows = []
        for side in ("started", "not_started"):
            row = {"repository": "broken", "started": cell(), "not_started": cell()}
            del row[side]["verdicts"]["failed"]
            broken_rows.append(("verdicts_by_repository", [row]))
        for metric in ("cpu_hours", "gib_hours"):
            row = {"repository": "broken", "cpu_hours": 1, "gib_hours": 1, metric: json.loads("1e309")}
            broken_rows.append(("usage", {"by_repository": [row]}))

        for part, broken in broken_rows:
            for mode in ("--json", "--full"):
                with self.subTest(part=part, broken=broken, mode=mode):
                    polls = [stats.Poll("vm1", stats.VALID, document=full_document(**{part: broken})),
                             stats.Poll("vm2", stats.VALID, document=good)]
                    code, out, err = stats.output(polls, stats.parse_args([mode], NOW), "team")
                    self.assertEqual((code, err), (0, []))
                    if mode == "--json":
                        pooled = json.loads(out[0], parse_constant=self.fail)["pool"]
                        [row] = pooled["verdicts_by_repository"]
                        self.assertEqual((row["repository"], row["started"]["verdicts"]["green"]), (repository, 2))
                        self.assertEqual(pooled["usage"]["by_repository"], [
                            {"repository": repository, "cpu_hours": 3, "gib_hours": 4}])
                    else:
                        self.assertNotIn("broken", "\n".join(out))
                        self.assertIn("usage by repository: healthy 3 cpu·h 4 GiB·h", out)

    def test_nonfinite_usage_leaves_healthy_breakdowns_and_older_rows(self):
        base = {"base": "team", "belonging": "confirmed"}
        project = {"project": "demo"}
        kind = {"run_kind": "unit"}
        for part, key_fields, metric, value in (
            ("by_base", base, "cpu_hours", float("inf")),
            ("by_project", project, "gib_hours", float("nan")),
            ("by_kind", kind, "cpu_hours", 10 ** 400),
        ):
            with self.subTest(part=part, metric=metric):
                malformed = full_document(usage={part: [{**key_fields, metric: value}]})
                older = full_document(usage={part: [{**key_fields, "cpu_hours": 2}]})
                polls = [stats.Poll("vm1", stats.VALID, document=malformed),
                         stats.Poll("vm2", stats.VALID, document=older)]

                code, out, _ = stats.output(polls, stats.parse_args(["--json"], NOW), "team")
                self.assertEqual(code, 0)
                pooled = json.loads(out[0], parse_constant=self.fail)["pool"]["usage"]
                self.assertEqual(pooled[part], [{**key_fields, "cpu_hours": 2, "gib_hours": 0}])
                code, _, _ = stats.output(polls, stats.parse_args(["--full"], NOW), "team")
                self.assertEqual(code, 0)

    def test_out_of_range_pooled_repository_usage_keeps_other_rows_and_vm_totals(self):
        cases = (("cpu_hours", 1e308), ("gib_hours", 1e308),
                 ("cpu_hours", 10 ** 308), ("gib_hours", 10 ** 308))
        for metric, hours in cases:
            with self.subTest(metric=metric, numeric_type=type(hours).__name__):
                huge = {"repository": "out-of-range", "cpu_hours": 1, "gib_hours": 1, metric: hours}
                later = {**huge, metric: 0.5}
                first = {"repository": "healthy", "cpu_hours": 1_000_000_000.000001, "gib_hours": 1_000_000_000.000001}
                second = {"repository": "healthy", "cpu_hours": 0.000001, "gib_hours": 0.000001}
                pooled = {"repository": "healthy", "cpu_hours": 1_000_000_000.000002, "gib_hours": 1_000_000_000.000002}
                polls = [stats.Poll("vm1", stats.VALID, document=full_document(usage={"by_repository": [huge]})),
                         stats.Poll("vm2", stats.VALID,
                                    document=full_document(usage={"by_repository": [huge, first]})),
                         stats.Poll("vm3", stats.VALID,
                                    document=full_document(usage={"by_repository": [later, second]}))]

                code, out, _ = stats.output(polls, stats.parse_args(["--json"], NOW), "team")
                self.assertEqual(code, 0)
                reply = json.loads(out[0], parse_constant=self.fail)
                self.assertEqual(reply["pool"]["usage"]["by_repository"], [pooled])
                self.assertEqual([vm["usage"]["by_repository"] for vm in reply["by_vm"]],
                                 [[huge], [first, huge], [second, later]])
                code, out, _ = stats.output(polls, stats.parse_args(["--full"], NOW), "team")
                self.assertEqual(code, 0)
                self.assertNotIn("out-of-range", "\n".join(out))

    def test_a_repository_is_pooled_across_two_vms_that_report_it(self):
        repository = "git.example.org:team/app.git"
        first = full_document(
            mine=mine(3, 0, 0), repositories={"items": [{"repository": repository, "grants": 2}],
                                            "rest": 0, "truncated": False},
            verdicts_by_repository=[{"repository": repository, "started": cell(green=2), "not_started": cell(infra=1)}],
            expired_by_repository=[{"repository": repository, "activation": 1, "lease": 0}],
            usage={"by_repository": [{"repository": repository, "cpu_hours": 1.25, "gib_hours": 3}]})
        second = full_document(
            mine=mine(5, 0, 0), repositories={"items": [{"repository": repository, "grants": 4}],
                                            "rest": 0, "truncated": False},
            verdicts_by_repository=[{"repository": repository, "started": cell(green=3, failed=1),
                                     "not_started": cell(infra=2)}],
            expired_by_repository=[{"repository": repository, "activation": 2, "lease": 4}],
            usage={"by_repository": [{"repository": repository, "cpu_hours": 3.5, "gib_hours": 2.25}]})
        polls = [stats.Poll("vm1", stats.VALID, document=first), stats.Poll("vm2", stats.VALID, document=second)]
        code, out, err = stats.output(polls, stats.parse_args(["--json"], NOW), "team")
        self.assertEqual((code, err), (0, []))
        pooled = json.loads(out[0])["pool"]
        self.assertEqual(pooled["mine"]["repositories"], [
            {"repository": repository, "grants": {"numerator": 6, "denominator": 8}}])
        [row] = pooled["verdicts_by_repository"]
        self.assertEqual(row["repository"], repository)
        self.assertEqual(row["started"]["verdicts"]["green"], 5)
        self.assertEqual(row["started"]["verdicts"]["failed"], 1)
        self.assertEqual(row["not_started"]["verdicts"]["infra"], 3)
        self.assertEqual(pooled["expired_by_repository"], [{"repository": repository, "activation": 3, "lease": 4}])
        self.assertEqual(pooled["usage"]["by_repository"], [
            {"repository": repository, "cpu_hours": 4.75, "gib_hours": 5.25}])

    def test_pooled_json_orders_repositories_and_empty_usage_base(self):
        first = full_document(mine=mine(6, 0, 0), repositories={
            "items": [{"repository": "beta", "grants": 2}, {"repository": "zulu", "grants": 4}],
            "rest": 0, "truncated": False,
        }, usage={"by_base": [{"base": "0", "belonging": "inferred", "cpu_hours": 1}]})
        second = full_document(mine=mine(3, 0, 0), repositories={
            "items": [{"repository": "alpha", "grants": 2}, {"repository": "zulu", "grants": 1}],
            "rest": 0, "truncated": False,
        }, usage={"by_base": [{"base": None, "belonging": "unknown", "cpu_hours": 1},
                              {"base": "", "belonging": "inferred", "cpu_hours": 1}]})
        transport = Transport({("u@h1", "stats"): ok(**first), ("u@h2", "stats"): ok(**second)})
        polls = stats.poll(vms(transport, 2), NOW - 86400, "team", True)

        code, out, err = stats.output(polls, stats.parse_args(["--json"], NOW), "team")

        self.assertEqual((code, err), (0, []))
        pooled = json.loads(out[0])["pool"]
        repositories = pooled["mine"]["repositories"]
        self.assertEqual([(row["repository"], row["grants"]["numerator"]) for row in repositories],
                         [("zulu", 5), ("alpha", 2), ("beta", 2)])
        self.assertEqual([row["base"] for row in pooled["usage"]["by_base"]], ["", "0", None])

    def test_full_prints_a_measured_zero_of_refusals_only_over_a_covered_window(self):
        coverage = vm_document()["coverage"]
        polls = [stats.Poll("vm1", stats.VALID, document=full_document()),
                 stats.Poll("vm2", stats.VALID, document=full_document(coverage=dict(coverage, refusals=None))),
                 stats.Poll("vm3", stats.VALID, document=full_document(coverage=dict(
                     coverage, refusals={"since": "2026-12-04T00:00:00Z", "incomplete_months": []}))),
                 stats.Poll("vm4", stats.VALID, document=full_document(coverage=dict(
                     coverage, refusals={"since": "2026-12-04T00:00:00Z", "incomplete_months": ["2026-12"]}),
                     refusals=[{"refusal": "draining", "count": 1}]))]
        _, out, _ = stats.output(polls, stats.parse_args(["--full"], NOW), "team")
        self.assertEqual([stats.refusal_coverage(result.document) for result in polls],
                         ["full", "none", "partial", "partial"])
        tail = out[out.index("wait for quota: 0 measured, p50 -, p95 -, max -"):]
        self.assertEqual(tail, [
            "wait for quota: 0 measured, p50 -, p95 -, max -", "your repositories (of 0 confirmed): -",
            "grants a day: -", "verdicts by project: -", "verdicts by repository: -", "verdicts by kind: -",
            "expired by project: -", "expired by repository: -", "expired by kind: -", "OOM: 0", "usage by base: -",
            "usage by project: -", "usage by repository: -", "usage by kind: -",
            "refusals: vm1 0; vm2 not measured (no history); vm3 0 (partial: since 2026-12-04T00:00:00Z); "
            "vm4 draining 1 (partial: since 2026-12-04T00:00:00Z, months incomplete 2026-12)",
            "broker refusals: 0", "grants (0):"])

    def test_with_no_valid_answer_json_still_prints_its_object_and_the_marks_go_to_stderr(self):
        polls = [stats.Poll("vm1", stats.TOO_OLD), stats.Poll("vm2", stats.FAILED, "internal_error"),
                 stats.Poll("vm3", stats.UNREACHABLE)]
        code, out, err = stats.output(polls, stats.parse_args(["--json"], NOW), "team")
        self.assertEqual(code, 2)
        document = json.loads("\n".join(out))
        self.assertEqual([(vm["label"], vm["outcome"], vm["code"]) for vm in document["vms"]],
                         [("vm1", "too_old", None), ("vm2", "failed", "internal_error"), ("vm3", "unreachable", None)])
        self.assertNotIn("pool", document)
        self.assertNotIn("grants", document)
        self.assertEqual(err, ["progon stats: no VM answered: vm1: server too old for stats, update it; "
                               "vm2: stats failed (internal_error); vm3 unreachable"])
        for argv in ([], ["--full"]):
            self.assertEqual(stats.output(polls, stats.parse_args(argv, NOW), "team"), (2, [], err))
        self.assertEqual(stats.short_lines(polls, "7d", "team"), (2, err))

    def test_json_keeps_a_late_coverage_and_the_refusals_it_misses(self):
        code, out, _ = stats.output(self.POLLS, stats.parse_args(["--json"], NOW), "team")
        coverage = json.loads(out[0])["vms"][1]["coverage"]
        self.assertEqual(code, 0)
        self.assertEqual(coverage["data_since"], "2026-11-03T00:00:00Z")
        self.assertEqual(coverage["refusals"], {"since": "2026-11-20T00:00:00Z", "incomplete_months": ["2026-11"]})


if __name__ == "__main__":
    unittest.main()
