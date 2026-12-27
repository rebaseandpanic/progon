"""`progon top` as a command: its arguments, modes, one-shot and `--watch`, exit codes, and what it asks the VMs."""

import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from progon import cli, reach, server, top
from progon.config import load_config
from progon.errors import EXIT_USAGE
from tests.test_stats import SILENT, fail, ok
from tests.test_top import DATES, announced, day, distribution, grant, host, reply, week_reply

ROOT = "/srv/top-root"
ESC = "\x1b"
CLEAR = "\x1b[H\x1b[2J"
SGR = re.compile(r"\x1b\[[0-9;]*m")


def answer(document):
    """The transport's reply carrying `document` (an `ok` answer of `status` or `stats`)."""
    return ok(**{key: value for key, value in document.items() if key != "ok"})


class Transport:
    """Answers (host, command) from `replies`: a reply, a list of replies one per call (the last one stays), or a
    callable of (argv, timeout). Every call is recorded as (host, command, argv, timeout)."""

    def __init__(self, replies, *, max_status_calls=None):
        self.replies = replies
        self.calls = []
        self.max_status_calls = max_status_calls
        self.status_calls = 0
        self.lock = threading.Lock()

    def run(self, host, argv, stdin=None, stdout=None, timeout=60, interrupt=None):
        with self.lock:
            if argv[2] == "status" and self.max_status_calls is not None:
                self.status_calls += 1
                if self.status_calls > self.max_status_calls:
                    raise AssertionError("watch kept polling without reaching the simulated Ctrl-C")
            self.calls.append((host, argv[2], list(argv), timeout))
            reply = self.replies[(host, argv[2])]
            if isinstance(reply, list):
                reply = reply.pop(0) if len(reply) > 1 else reply[0]
        return reply(argv, timeout) if callable(reply) else reply

    def commands(self):
        return [(host, command) for host, command, _, _ in self.calls]


class WatchStopped(KeyboardInterrupt):
    """The test clock's simulated Ctrl-C."""


class Clock:
    """The client's clocks: `sleep` moves both; Ctrl-C comes once `stop` seconds have passed."""

    def __init__(self, wall="2026-12-15T12:00:00Z", stop=None, poll_seconds=0):
        self.wall = float(top.moment(wall))
        self.mono = 1000.0
        self.stop = None if stop is None else self.mono + stop
        self.starts = []
        self.sleeps = []
        self.poll_seconds = poll_seconds  # how long each cycle's poll takes, set by the test

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.advance(seconds)
        if self.stop is not None and self.mono >= self.stop:
            raise WatchStopped


class Terminal(io.StringIO):
    def isatty(self):
        return True


class Environment(unittest.TestCase):
    """A home, a config of two VMs with their own root, and a run owner the server would refuse: `top` needs none."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "profiles").mkdir()
        environment = mock.patch.dict(os.environ, {
            "PROGON_CONFIG": str(self.root / "none.toml"), "PROGON_HOME": str(self.root / "home"),
            "PROGON_OWNER": "-" + "x" * 200, "PROGON_VM_HOSTS": "u@h1,u@h2", "PROGON_VM_ROOT": ROOT,
            "PROGON_PROFILE_PATH": str(self.root / "profiles")})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("NO_COLOR", None)

    def main(self, argv, replies):
        transport = Transport(replies)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("progon.server.local_transport", return_value=transport) as local, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        self.local_transport = local  # how the transport was made: from the configuration
        return code, out.getvalue(), err.getvalue(), transport

    def stats_code(self, replies):
        """The exit code of `progon stats` on the same pool (its base needs an owner the server takes)."""
        with mock.patch.dict(os.environ, {"PROGON_OWNER": "agent"}):
            return self.main(["stats"], replies)[0]

    def run_top(self, options, replies, out=None, clock=None, environ=None):
        # Bound polling independently of the clock: a missing pause won't advance it to the interrupt.
        transport = Transport(replies, max_status_calls=100 if options.watch is not None else None)
        out = out if out is not None else io.StringIO()
        err = io.StringIO()
        clock = clock or Clock()
        try:
            code = top.run(load_config(), transport, options, out, err, clock, environ or {})
        except WatchStopped:
            self.fail("top --watch must return an exit code after the simulated Ctrl-C")
        return code, out.getvalue(), err.getvalue(), transport


def pool(first=None, second=None, week=None):
    """Replies of two VMs: `status` of each (a document or a transport reply) and their week."""
    def of(document):
        return answer(document) if isinstance(document, dict) else document
    return {("u@h1", "status"): of(first if first is not None else reply(host=host(load1=1))),
            ("u@h2", "status"): of(second if second is not None else reply(host=host(load1=1))),
            ("u@h1", "stats"): of(week if week is not None else week_reply()),
            ("u@h2", "stats"): of(week if week is not None else week_reply())}


class ArgumentsTest(Environment):
    """Row 57: the arguments, checked before the VM settings and any VM."""

    def test_watch_takes_n_of_at_least_5_and_10_without_it(self):
        self.assertEqual(top.parse_args(["--watch"]), top.Options(watch=10))
        self.assertEqual(top.parse_args(["--watch", "5"]), top.Options(watch=5))
        self.assertEqual(top.parse_args(["--watch=30", "--plain"]), top.Options(plain=True, watch=30))
        self.assertEqual(top.parse_args(["--plain", "--watch", "30"]), top.Options(plain=True, watch=30))
        self.assertEqual(top.parse_args(["--watch", "--json"]), top.Options(json=True, watch=10))
        self.assertEqual(top.parse_args([]), top.Options())

    def test_a_wrong_argument_is_64_before_any_vm_and_before_the_vm_settings(self):
        del os.environ["PROGON_VM_HOSTS"]
        for argv, bad in ((["top", "--watch", "4"], "4"), (["top", "--watch", "0"], "0"),
                          (["top", "--watch", "x"], "x"), (["top", "--watch", "5.5"], "5.5"),
                          (["top", "--plain", "--json"], None), (["top", "--bogus"], "--bogus"),
                          (["top", "unit"], "unit"), (["top", "--watch", "--watch"], None)):
            with self.subTest(argv=argv):
                code, out, err, _ = self.main(argv, {})
                self.local_transport.assert_not_called()
                self.assertEqual((code, out), (EXIT_USAGE, ""))
                self.assertTrue(err.startswith("progon: "), err)
                self.assertNotIn("not configured", err)
                self.assertIn(top.USAGE, err)
                if bad is not None:  # the argument refused is named
                    self.assertIn(repr(bad), err)

    def test_without_the_vm_settings_a_right_command_is_a_configuration_error(self):
        del os.environ["PROGON_VM_HOSTS"]
        code, out, _, transport = self.main(["top"], {})
        self.assertEqual(code, EXIT_USAGE)
        self.assertIn("not configured: vm.hosts", out)
        self.assertEqual(transport.calls, [])


class ModesTest(Environment):
    """Row 58: colour on a terminal, NO_COLOR, plain, not a terminal, JSON."""

    def test_a_terminal_gets_colour_and_a_cleared_screen(self):
        _, out, _, _ = self.run_top(top.Options(), pool(), out=Terminal())
        self.assertTrue(out.startswith(CLEAR), out[:20])
        self.assertIn("\x1b[3", out)

    def test_no_color_turns_off_the_colour_only(self):
        clock = Clock(stop=25)
        _, out, _, _ = self.run_top(top.Options(watch=10), pool(), out=Terminal(), clock=clock,
                                    environ={"NO_COLOR": "1"})
        self.assertEqual(out.count(CLEAR), 3)
        self.assertNotIn("\x1b[3", out.replace(CLEAR, ""))
        _, out, _, _ = self.run_top(top.Options(), pool(), out=Terminal(), environ={"NO_COLOR": ""})
        self.assertIn("\x1b[3", out)

    def test_no_color_is_read_from_the_environment_of_the_process(self):
        out = Terminal()
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            code = top.run(load_config(), Transport(pool()), top.Options(), out, io.StringIO(), Clock())
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b[3", out.getvalue())

    def test_a_coloured_frame_is_cut_to_the_width_of_the_terminal(self):
        class Sized(Terminal):
            def fileno(self):
                return 1
        with mock.patch("os.get_terminal_size", return_value=os.terminal_size((40, 24))):
            _, out, _, _ = self.run_top(top.Options(), pool(), out=Sized())
        widths = [len(SGR.sub("", line)) for line in out.replace(CLEAR, "").splitlines()]
        self.assertTrue(all(width <= 40 for width in widths), widths)
        self.assertEqual(max(widths), 40)

    def test_plain_or_no_terminal_has_no_escape_and_frames_one_after_another(self):
        class PlainTerminal(Terminal):
            def fileno(self):
                raise AssertionError("plain rendering does not require the terminal's file descriptor")

        for options, out in ((top.Options(plain=True, watch=10), PlainTerminal()), (top.Options(watch=10), io.StringIO())):
            with self.subTest(plain=options.plain):
                _, text, _, _ = self.run_top(options, pool(), out=out, clock=Clock(stop=15))
                self.assertNotIn(ESC, text)
                frames = text.split("\n\nprogon top ")
                self.assertEqual(len(frames), 2)
                self.assertTrue(text.startswith("progon top "))

    def test_json_is_one_object_per_line(self):
        _, text, _, _ = self.run_top(top.Options(json=True, watch=10), pool(), out=Terminal(), clock=Clock(stop=25))
        lines = text.splitlines()
        self.assertEqual(len(lines), 3)
        self.assertNotIn(ESC, text)
        for line in lines:
            self.assertEqual((json.loads(line)["format"], json.loads(line)["root"]), (1, ROOT))


class OneShotTest(Environment):
    """Row 59: one cycle: 0 with an answer, the code of `progon stats` without one; an older pool is unknown."""

    def test_0_while_a_vm_answers(self):
        code, out, err, _ = self.main(["top"], pool(second=SILENT))
        self.assertEqual((code, err), (0, ""))
        self.assertIn("vm2   no answer: ssh: connect to host h port 22: Connection refused", out)
        [made] = self.local_transport.call_args_list  # one transport, for the VMs of the configuration
        self.assertEqual(made.args[0].hosts, ["u@h1", "u@h2"])

    def test_no_answer_is_the_code_of_stats_with_the_reasons_on_stderr(self):
        silent = {("u@h1", "status"): SILENT, ("u@h2", "status"): fail("state_corrupt"),
                  ("u@h1", "stats"): SILENT, ("u@h2", "stats"): SILENT}
        code, out, err, transport = self.main(["top"], silent)
        stats_code = self.stats_code(silent)
        self.assertEqual((code, out), (stats_code, ""))
        self.assertEqual(err, "progon top: no VM answered: vm1 no answer: ssh: connect to host h port 22: Connection "
                              "refused; vm2 error: state_corrupt\n")
        self.assertNotIn("stats", [command for _, command in transport.commands()])
        code, out, err, _ = self.main(["top", "--json"], silent)
        self.assertEqual((code, err), (stats_code, ""))
        document = json.loads(out)
        self.assertEqual({key: document[key] for key in ("grants", "waiting", "week", "top")},
                         {"grants": None, "waiting": None, "week": None, "top": None})
        self.assertEqual([vm["sources"]["status"]["state"] for vm in document["vms"]], ["no_answer", "error"])

    def test_a_pool_of_older_servers_is_too_old_and_unknown_with_exit_0(self):
        old = reply(features=["export_paths", "token_stdin", "report", "stats", "repository"], active=3)
        code, out, err, transport = self.main(["top"], pool(old, old))
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertEqual([line for line in lines if "server too old for top" in line],
                         ["vm1   server too old for top (needs pool_status, wait_announce, stats_week)     3",
                          "vm2   server too old for top (needs pool_status, wait_announce, stats_week)     3"])
        self.assertEqual(lines[lines.index("RUNNING NOW") + 1], "unknown")
        self.assertEqual(lines[lines.index("WAITING FOR QUOTA") + 1], "unknown")
        self.assertIn("unknown (0 of 2 VMs)", lines)
        self.assertIn("TOP 7 DAYS, CPU·h    unknown", lines)
        self.assertNotIn("stats", [command for _, command in transport.commands()])


class WatchTest(Environment):
    """Row 60: data, the whole pool lost, back again, Ctrl-C, in each mode; the cycles' starts."""

    def test_bad_grant_only_hides_its_vms_grants_in_one_shot_and_watch(self):
        healthy = reply(grants=[grant(project="healthy")])
        for field, value in (("state", []), ("state", {}), ("cpu", 10 ** 400)):
            for watch in (None, 10):
                with self.subTest(field=field, value=value, watch=watch):
                    broken = reply(grants=[grant(**{field: value})])
                    replies = pool(broken, healthy)
                    replies["u@h1", "status"] = [answer(broken), answer(reply())]
                    options = top.Options(json=True, watch=watch)
                    code, out, err, _ = self.run_top(options, replies, clock=Clock(stop=15))

                    self.assertEqual((code, err), (0, ""))
                    frames = [json.loads(line) for line in out.splitlines()]
                    self.assertEqual(len(frames), 1 if watch is None else 2)
                    first = frames[0]
                    self.assertEqual(first["vms"][0]["parts"]["grants"]["state"], "bad_reply")
                    self.assertEqual(first["vms"][0]["parts"]["load"]["state"], "ok")
                    self.assertEqual([entry["project"] for entry in first["grants"]], ["healthy"])
                    if watch is not None:
                        self.assertEqual(frames[1]["vms"][0]["parts"]["grants"]["state"], "ok")

    def sequence(self):
        lost = SILENT
        return {("u@h1", "status"): [answer(reply(host=host(load1=1), grants=[grant(project="before")])), lost,
                                     answer(reply(host=host(load1=1), grants=[grant(project="after")]))],
                ("u@h2", "status"): [answer(reply(host=host(load1=1))), fail("state_corrupt"),
                                     answer(reply(host=host(load1=1)))],
                ("u@h1", "stats"): answer(week_reply()), ("u@h2", "stats"): answer(week_reply())}

    def test_a_lost_cycle_is_a_whole_frame_and_the_command_goes_on_to_ctrl_c(self):
        for name, options, out in (("colour", top.Options(watch=10), Terminal()),
                                   ("plain", top.Options(plain=True, watch=10), io.StringIO()),
                                   ("json", top.Options(json=True, watch=10), io.StringIO())):
            with self.subTest(name):
                code, text, err, _ = self.run_top(options, self.sequence(), out=out, clock=Clock(stop=25))
                self.assertEqual((code, err), (0, ""))
                if options.json:
                    frames = [json.loads(line) for line in text.splitlines()]
                    self.assertEqual(len(frames), 3)
                    self.assertEqual((frames[1]["grants"], frames[1]["waiting"]),
                                     (None, {"items": None, "incomplete": []}))
                    self.assertEqual([vm["sources"]["status"]["state"] for vm in frames[1]["vms"]],
                                     ["no_answer", "error"])
                    self.assertEqual([vm["vm"] for vm in frames[1]["week"]["vms"]], ["vm1", "vm2"])
                    self.assertEqual(frames[1]["week"]["vms"][0]["age_seconds"], 10.0)
                    self.assertEqual([g["project"] for g in frames[2]["grants"]], ["after"])
                    continue
                frames = text.replace(CLEAR, "\0").replace("\n\nprogon top ", "\0progon top ").strip("\0").split("\0")
                self.assertEqual(len(frames), 3)
                lost = [line for line in frames[1].splitlines()]
                self.assertIn("vm1   no answer: ssh: connect to host h port 22: Connection refused", lost)
                self.assertIn("vm2   error: state_corrupt", lost)
                self.assertEqual(lost[lost.index("RUNNING NOW") + 1], "unknown")
                self.assertEqual(lost[lost.index("WAITING FOR QUOTA") + 1], "unknown")
                self.assertEqual(len([line for line in lost if line[:2].isdigit() and line[2] == "."]), 8)
                self.assertIn(" before ", frames[0].replace("\x1b", " "))
                self.assertIn(" after ", frames[2].replace("\x1b", " "))
                self.assertNotIn(" before ", frames[2])

    def test_cycles_start_every_n_seconds_and_at_once_after_a_long_poll(self):
        clock = Clock(stop=70)
        durations = iter([9, 10, 14, 2, 25, 1])  # the first poll leaves 1 s and the second leaves none
        starts = []
        original = top.poll_status

        def poll(servers):
            starts.append(clock.mono - 1000)
            clock.advance(next(durations))
            return original(servers)
        replies = pool()
        with mock.patch.object(top, "poll_status", poll):
            code, _, _, _ = self.run_top(top.Options(plain=True, watch=10), replies, clock=clock)
        self.assertEqual(code, 0)
        self.assertEqual(starts, [0, 10, 20, 34, 44, 69])
        self.assertEqual(clock.sleeps, [1, 8, 9])


class CallsTest(Environment):
    """Row 61: one `status` per VM a cycle, the week only when due, both stages at once, nothing else asked, the
    backoff memory neither read nor written."""

    def test_the_calls_of_one_shot_and_of_a_watch_across_midnight(self):
        memory = reach.HostMemory(self.root / "home")
        memory.failed("u@h1", time.time(), "ssh: connect to host h1 port 22: Connection timed out")
        before = {path.name: path.read_bytes() for path in (self.root / "home" / reach.DIRECTORY).iterdir()}
        self.assertIsNotNone(memory.backed_off("u@h1"))
        code, _, _, transport = self.main(["top"], pool())
        self.assertEqual(code, 0)
        self.assertEqual(sorted(transport.commands()), [("u@h1", "stats"), ("u@h1", "status"), ("u@h2", "stats"),
                                                        ("u@h2", "status")])
        clock = Clock(wall="2026-12-15T23:57:00Z", stop=330)
        week_next = week_reply(dates=DATES[1:] + ["2026-12-16"])
        replies = pool()

        def week(argv, timeout):
            return answer(week_next if argv[-1] == "2026-12-09" else week_reply())
        replies[("u@h1", "stats")] = replies[("u@h2", "stats")] = week
        _, _, _, transport = self.run_top(top.Options(json=True, watch=10), replies, clock=clock)
        cycles = 33  # starts at 0, 10, ..., 320 s: the sleep that reaches 330 s is Ctrl-C
        statuses = [call for call in transport.calls if call[1] == "status"]
        weeks = [call for call in transport.calls if call[1] == "stats"]
        self.assertEqual(len(statuses), 2 * cycles)
        for host_name, command, argv, timeout in statuses:
            self.assertEqual(argv, ["python3", ROOT + "/bin/progon-server.pyz", "status", "--protocol", "1", "--owner",
                                    "progon-top"])
            self.assertEqual(timeout, server.TIMEOUTS["status"])
        # weeks at 0 s, and at 180 s when 23:57 + 180 s is the new UTC date 16.12; at 300 s the data of 180 s
        # are 120 s old, so none is due before the end
        self.assertEqual([(argv[-1], timeout) for _, _, argv, timeout in weeks],
                         [("2026-12-08", 15)] * 2 + [("2026-12-09", 15)] * 2)
        self.assertEqual(weeks[0][2][2:], ["stats", "--protocol", "1", "--week", "2026-12-08"])
        self.assertEqual(set(command for _, command, _, _ in transport.calls), {"status", "stats"})
        after = {path.name: path.read_bytes() for path in (self.root / "home" / reach.DIRECTORY).iterdir()}
        self.assertEqual(after, before)

    def test_each_stage_asks_the_vms_at_once(self):
        arrived = {"status": threading.Event(), "stats": threading.Event()}

        def first(command, document):
            def reply_(argv, timeout):
                if not arrived[command].wait(5):
                    raise AssertionError("vm2 was not asked while vm1's %s was going on" % command)
                return answer(document)
            return reply_

        def second(command, document):
            def reply_(argv, timeout):
                arrived[command].set()
                return answer(document)
            return reply_
        replies = {("u@h1", "status"): first("status", reply()), ("u@h2", "status"): second("status", reply()),
                   ("u@h1", "stats"): first("stats", week_reply()), ("u@h2", "stats"): second("stats", week_reply())}
        code, out, _, _ = self.run_top(top.Options(json=True), replies)
        self.assertEqual(code, 0)
        self.assertEqual([vm["sources"]["week"]["state"] for vm in json.loads(out)["vms"]], ["ok", "ok"])


class ReservedNameTest(Environment):
    """Row 62: `top` is the command, never a project, also when parsed again after an update."""

    def test_a_profile_named_top_is_not_run_and_no_vm_is_asked(self):
        (self.root / "profiles" / "top.toml").write_text('schema = 1\nroot = "."\n[defaults]\nadapter = "go"\n'
                                                         'image = "golang:1.27"\n[kind.unit]\n')
        with mock.patch("progon.cli.auto_update", side_effect=AssertionError("auto update")), \
                mock.patch("progon.orchestrate.prepare", side_effect=AssertionError("the project ran")):
            code, out, err, transport = self.main(["top", "unit"], pool())
            self.assertEqual((code, out, transport.calls), (EXIT_USAGE, "", []))
            self.assertIn("is named after the command `progon top`", err)
            code, out, _, transport = self.main(["top"], pool())
            self.assertEqual(code, 0)


class PartialPoolTest(Environment):
    """Row 76: an error answer is no answer; one partly good `ok` is enough; damaged parts are told apart."""

    def test_json_preserves_the_week_when_a_pooled_wait_count_is_too_large(self):
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(640)
        count = 6 * 10**639
        week = week_reply(days={7: day(DATES[7], cpu_hours=1.5, wait=distribution([(1, 2), (7, count)]))},
                          projects=[("alpha", 1.5)])

        code, out, err, _ = self.run_top(top.Options(json=True), pool(week=week))

        self.assertEqual((code, err), (0, ""))
        document = json.loads(out)
        self.assertEqual(list(document)[:3], ["format", "at", "root"])
        self.assertEqual([vm["sources"]["week"]["state"] for vm in document["vms"]], ["ok", "ok"])
        self.assertEqual(document["week"]["capacity_cpu"], 16)
        today = document["week"]["days"][7]
        self.assertEqual((today["date"], today["cpu_hours"], today["p95"]), (DATES[7], 3, 7))
        self.assertIsNone(today["wait"]["n"])
        self.assertEqual(today["wait"]["exact"], [[1, 4], [7, None]])
        self.assertEqual(document["top"]["projects"], [{"project": "alpha", "cpu_hours": 3}])

    def test_errors_everywhere_are_a_lost_pool(self):
        replies = {("u@h1", "status"): fail("state_corrupt"), ("u@h2", "status"): fail("state_corrupt"),
                   ("u@h1", "stats"): SILENT, ("u@h2", "stats"): SILENT}
        stats_code = self.stats_code(replies)
        code, out, _, transport = self.main(["top"], replies)
        self.assertEqual((code, out), (stats_code, ""))
        code, out, _, transport = self.main(["top", "--json"], replies)
        document = json.loads(out)
        self.assertEqual(code, stats_code)
        self.assertEqual([vm["sources"]["status"] for vm in document["vms"]],
                         [{"state": "error", "reason": "state_corrupt", "at": None}] * 2)
        self.assertEqual(document["week"], None)
        self.assertNotIn("stats", [command for _, command in transport.commands()])

    def test_one_partly_good_answer_among_errors_is_exit_0(self):
        replies = pool(reply(host=host(load1=1), grants="?", waiting=[announced()]), fail("internal_error"))
        code, out, err, transport = self.main(["top"], replies)
        self.assertEqual((code, err), (0, ""))
        lines = out.splitlines()
        self.assertTrue(lines[lines.index("RUNNING NOW") + 1:][:2] == ["unknown", "incomplete: vm1 (bad reply)"],
                        lines)
        self.assertTrue(lines[lines.index("WAITING FOR QUOTA") + 1].split()[:2] == ["demo", "unit"], lines)
        self.assertIn("%", [line for line in lines if line.startswith("vm1 ")][0])
        self.assertEqual([host_name for host_name, command in transport.commands() if command == "stats"], ["u@h1"])

    def test_damaged_grants_and_damaged_announcements_are_told_apart_in_text_and_json(self):
        replies = pool(reply(host=host(load1=1), grants="?"), reply(host=host(load1=1), waiting="?"))
        _, out, _, _ = self.main(["top"], replies)
        lines = out.splitlines()
        self.assertIn("incomplete: vm1 (bad reply)", lines[lines.index("RUNNING NOW"):lines.index("WAITING FOR QUOTA")])
        self.assertIn("incomplete: vm1, vm2", lines[lines.index("WAITING FOR QUOTA"):])
        _, out, _, _ = self.main(["top", "--json"], replies)
        document = json.loads(out)
        self.assertEqual([(vm["parts"]["grants"]["state"], vm["parts"]["waiting"]["state"]) for vm in document["vms"]],
                         [("bad_reply", "ok"), ("ok", "bad_reply")])
        self.assertEqual(document["waiting"]["incomplete"], ["vm1", "vm2"])


if __name__ == "__main__":
    unittest.main()
