"""`progon stats` (client): its arguments and window, the poll of the VMs, the pool, the output."""

import calendar
import copy
import json
import math
import re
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
FIXTURES = Path(__file__).parent / "fixtures" / "stats"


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


# ---- the pool and the short output (T014) ---------------------------------------------------------------------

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
    """The short output: at most 6 lines, the pool over the valid answers (US-1, US-6, ИНВ-1, ИНВ-5, ИНВ-9)."""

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

    def test_pool_percentiles_come_from_the_merged_distributions(self):
        first, second = [1, 2, 3], [100, 100, 100, 100, 130]
        merged = stats.merge_distributions([distribution(first), distribution(second)])
        self.assertEqual((merged["n"], merged["max"]), (8, 130))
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


# ---- --json and --full (T015) ------------------------------------------------------------------------------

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


class FullAndJsonTest(unittest.TestCase):
    """`--json` and `--full` (US-2, US-6, ФТ-001, ФТ-007, SC-004, SC-008, SC-010, SC-011, SC-019)."""

    POLLS = [stats.Poll("vm1", stats.VALID, document=VM1_FULL), stats.Poll("vm2", stats.VALID, document=VM2_FULL),
             stats.Poll("vm3", stats.UNREACHABLE)]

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
                # the grants of every VM in the order of their end, with all of ФТ-001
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
        self.assertIn("refusals: vm1 0; vm2 not measured (no history); vm3 0 (partial: since 2026-12-04T00:00:00Z); "
                      "vm4 draining 1 (partial: since 2026-12-04T00:00:00Z, months incomplete 2026-12)", out)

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

    def test_json_keeps_a_late_coverage_and_the_refusals_it_misses(self):
        code, out, _ = stats.output(self.POLLS, stats.parse_args(["--json"], NOW), "team")
        coverage = json.loads(out[0])["vms"][1]["coverage"]
        self.assertEqual(code, 0)
        self.assertEqual(coverage["data_since"], "2026-11-03T00:00:00Z")
        self.assertEqual(coverage["refusals"], {"since": "2026-11-20T00:00:00Z", "incomplete_months": ["2026-11"]})


if __name__ == "__main__":
    unittest.main()
