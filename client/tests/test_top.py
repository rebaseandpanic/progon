"""The model of `progon top`: the poll of the pool, the sources and parts of each VM, the week of each VM,
WHOSE, RUNNING NOW, WAITING FOR QUOTA, WEEK, TOP 7 DAYS and the `--json` document."""

import calendar
import hashlib
import json
import sys
import threading
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest import mock

from progon import server, top, topview

TODAY = "2026-12-15"
DATES = ["2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14",
         "2026-12-15"]
VM_NOW = "2026-12-15T12:07:00Z"
VM_EPOCH = calendar.timegm((2026, 12, 15, 12, 7, 0))
ALL = ["export_paths", "token_stdin", "report", "stats", "repository", "pool_status", "wait_announce", "stats_week"]
HASH_A = "a" * 64
HASH_B = "b" * 64


def at(seconds_before):
    """The moment `seconds_before` before VM_NOW."""
    return server.utc_moment(VM_EPOCH - seconds_before)


def host(**changes):
    values = {"load1": 9.5, "cores": 8, "memory_total_mib": 32768, "memory_available_mib": 12288.5,
              "disk_total_mib": 512000, "disk_free_mib": 200000.25, "disk_available_mib": 174400.75}
    values.update(changes)
    return values


def grant(grant_id="g1", owner="me@box/claude=0123456789ab", project="demo", kind="unit",
          repository="https://example.org/team/demo.git", state="running", started=600, created=700, overdue=None,
          timeout=3000, cpu=2, memory=2048, key_hash=HASH_A):
    """A live grant of `status` (protocol §3), started `started` and acquired `created` seconds before VM_NOW."""
    return {"grant_id": grant_id, "owner": owner, "project": project, "repository": repository, "kind": kind,
            "state": state, "overdue": overdue, "request_key_hash": key_hash, "cpu": cpu, "memory_mib": memory,
            "disk_mib": 1024, "created_at": at(created), "started_at": None if state == "offered" else at(started),
            "finished_at": at(10) if state == "exited" else None, "activation_deadline": at(-300),
            "lease_deadline": None if state == "offered" else at(-3600), "timeout_seconds": timeout}


def announced(owner="me@box/claude=0123456789ab", key_hash=HASH_A, waited=60, project="demo", kind="unit", cpu=1.5):
    return {"owner": owner, "project": project, "kind": kind, "request_key_hash": key_hash, "cpu": cpu,
            "memory_mib": 1024, "disk_mib": 2048, "started_at": at(waited), "expires_at": at(-120),
            "waited_seconds": waited}


def _copies(records):
    """A list of copies of the records; anything else (a damaged part) as it is."""
    return [dict(record) for record in records] if isinstance(records, (list, tuple)) else records


def reply(features=ALL, grants=(), waiting=(), incomplete=False, room_disk=4096, active=None, draining=None,
          **changes):
    """An `ok` answer of `status` with the fields of the features named."""
    if active is None:
        active = len(grants) if isinstance(grants, (list, tuple)) else 0
    answer = {"ok": True, "room": {"cpu": 4, "memory_mib": 8192, "disk_mib": room_disk},
              "capacity": {"cpu": 8, "memory_mib": 30000, "disk_mib": 400000},
              "active_grants": active, "own": [], "draining": draining,
              "network_ipv6": "off", "features": list(features)}
    if "pool_status" in features:
        answer.update({"now": VM_NOW, "host": host(), "grants": _copies(grants)})
    if "wait_announce" in features:
        answer.update({"waiting": _copies(waiting), "waiting_incomplete": incomplete})
    answer.update(changes)
    return answer


def error(code, message="m"):
    return server.ServerError("vm", "status", code, message)


def distribution(cells=(), maximum=None):
    """A distribution of exact seconds: cells [[second, count]]."""
    cells = [list(cell) for cell in cells]
    return {"n": sum(count for _, count in cells), "max": maximum if maximum is not None else
            (max(second for second, _ in cells) if cells else None), "exact": cells, "geometric": [],
            "exact_limit": 20, "alpha": 0.05}


def day(date, cpu_hours=0, wait=None, state="full", reasons=()):
    nothing = state == "none"
    return {"day": date, "since": date + "T00:00:00Z", "until": date + "T23:59:59Z",
            "cpu_hours": None if nothing else cpu_hours,
            "wait": None if nothing else (wait if wait is not None else distribution()),
            "coverage": {"state": state, "reasons": list(reasons)}}


def week_reply(now=VM_NOW, capacity=8, days=None, projects=(), top_state="full", top_reasons=(),
               top_since="2026-12-08T12:07:00Z", top_until=VM_NOW, dates=DATES):
    """An answer of `stats --week`: `days` {index: day record} over full empty days."""
    records = [day(date) for date in dates]
    for index, record in (days or {}).items():
        records[index] = record
    return {"ok": True, "format": 1, "week": {
        "now": now, "capacity_cpu": capacity, "days": records,
        "top": {"since": top_since, "until": top_until,
                "projects": [{"project": name, "cpu_hours": hours} for name, hours in projects],
                "coverage": {"state": top_state, "reasons": list(top_reasons)}}}}


class Vm:
    """One VM's server: `status` and `stats --week` answer what the test set, every call is recorded."""

    def __init__(self, label, status=None, week=None):
        self.label = label
        self.memory = None
        self.status_outcome = status if status is not None else reply()
        self.week_outcome = week if week is not None else week_reply()
        self.owners = []
        self.weeks = []
        self.lock = threading.Lock()

    @staticmethod
    def _answer(outcome):
        if isinstance(outcome, Exception):
            raise outcome
        return json.loads(json.dumps(outcome))

    def status(self, owner, timeout=None):
        with self.lock:
            self.owners.append(owner)
        return self._answer(self.status_outcome)

    def week(self, first_day, timeout=None):
        with self.lock:
            self.weeks.append(first_day)
        return self._answer(self.week_outcome)


class Clock:
    def __init__(self, wall="2026-12-15T12:00:00Z"):
        self.wall = float(top.moment(wall))
        self.mono = 5000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds


def statuses(*outcomes):
    return [top.vm_status("vm%d" % index, outcome) for index, outcome in enumerate(outcomes, 1)]


def shot(*outcomes, cache=None, wall="2026-12-15T12:00:00Z"):
    """The Frame of answers given without a poll."""
    clock = Clock(wall)
    return top.frame(statuses(*outcomes), cache or top.WeekCache(), clock.time(), clock.monotonic())


def part(state, reason=None):
    return {"state": state, "reason": reason}


GOOD = part("ok")


class PollStatusTest(unittest.TestCase):
    """Row 39: the unit of failure is the `status` call; each part of an `ok` answer is good or not on its own."""

    def test_every_vm_is_asked_with_the_owner_of_top_and_its_source_kept_in_config_order(self):
        vms = [Vm("vm1"), Vm("vm2", error("ssh_failed", "ssh: connect to host h port 22: Network is unreachable")),
               Vm("vm3", error("call_timeout", "no reply within 60 s")), Vm("vm4", error("state_corrupt")),
               Vm("vm5", error("bad_reply", "exit 1: Traceback")), Vm("vm6", RuntimeError("boom"))]
        polled = top.poll_status(vms)
        self.assertEqual([vm.owners for vm in vms], [["progon-top"]] * 6)
        self.assertEqual([vm.label for vm in polled], ["vm1", "vm2", "vm3", "vm4", "vm5", "vm6"])
        self.assertEqual([vm.source for vm in polled], [
            {"state": "ok", "reason": None, "at": VM_NOW},
            {"state": "no_answer", "reason": "ssh: connect to host h port 22: Network is unreachable", "at": None},
            {"state": "no_answer", "reason": "no reply within 60 s", "at": None},
            {"state": "error", "reason": "state_corrupt", "at": None},
            {"state": "bad_reply", "reason": "exit 1: Traceback", "at": None},
            {"state": "error", "reason": "RuntimeError", "at": None}])  # a defect of one VM's call is its state
        self.assertEqual(polled[0].parts, {"load": GOOD, "grants": GOOD, "waiting": GOOD})
        for vm in polled[1:]:
            self.assertEqual(vm.parts, {name: {"state": vm.source["state"], "reason": vm.source["reason"]}
                                        for name in ("load", "grants", "waiting")})
        self.assertEqual([vm.answered for vm in polled], [True, False, False, False, False, False])

    def test_a_server_without_a_feature_has_that_part_too_old_and_its_count_kept(self):
        old, no_waits = statuses(reply(features=["stats", "repository"], active=3),
                                 reply(features=["stats", "pool_status"]))
        self.assertEqual(old.parts, {"load": part("too_old", "pool_status"), "grants": part("too_old", "pool_status"),
                                     "waiting": part("too_old", "wait_announce")})
        self.assertEqual(no_waits.parts, {"load": GOOD, "grants": GOOD, "waiting": part("too_old", "wait_announce")})
        entry = top.document(shot(reply(features=["stats"], active=3)), "/srv/runs")["vms"][0]
        self.assertEqual((entry["active_grants"], entry["load"], entry["sources"]["status"]["state"]), (3, None, "ok"))
        unnamed = top.vm_status("vm1", {"ok": True, "active_grants": 1})  # a server that names no feature at all
        self.assertEqual(unnamed.parts, {"load": part("too_old", "pool_status"),
                                         "grants": part("too_old", "pool_status"),
                                         "waiting": part("too_old", "wait_announce")})
        self.assertIsNone(top.document(shot(reply(active=-1)), "/srv/runs")["vms"][0]["active_grants"])

    def test_a_part_named_but_missing_or_unreadable_fails_alone(self):
        no_project = grant()
        del no_project["project"]
        not_started = grant()
        not_started["started_at"] = None  # running, yet without a start
        not_an_object = reply()
        not_an_object["grants"] = [5]
        no_project_waits = announced()
        del no_project_waits["project"]
        cases = {"host null": (reply(host=None), "load", "host: null"),
                 "load1 a text": (reply(host=host(load1="9.5")), "load", "host.load1"),
                 "load1 a boolean": (reply(host=host(load1=True)), "load", "host.load1"),
                 "load1 not finite": (reply(host=host(load1=float("nan"))), "load", "host.load1"),
                 "room without disk": (reply(room={"cpu": 4, "memory_mib": 8192}), "load", "room.disk_mib"),
                 "grants not a list": (reply(grants="none"), "grants", "grants"),
                 "a grant not an object": (not_an_object, "grants", "grants[0].not an object"),
                 "a grant without a field": (reply(grants=[no_project]), "grants", "grants[0].project"),
                 "a grant's project not a text": (reply(grants=[grant(project=5)]), "grants", "grants[0].project"),
                 "a grant's project empty": (reply(grants=[grant(project="")]), "grants", "grants[0].project"),
                 "a running grant without a start": (reply(grants=[not_started]), "grants", "grants[0].started_at"),
                 "waiting not a list": (reply(waiting={}), "waiting", "waiting"),
                 "an announcement without a field": (reply(waiting=[no_project_waits]), "waiting",
                                                     "waiting[0].project"),
                 "waiting_incomplete not a boolean": (reply(incomplete="no"), "waiting", "waiting_incomplete")}
        for name, (answer, broken, reason) in cases.items():
            with self.subTest(name):
                vm = top.vm_status("vm1", answer)
                self.assertEqual(vm.source["state"], "ok")
                self.assertEqual(vm.parts, {other: part("bad_reply", reason) if other == broken else GOOD
                                            for other in ("load", "grants", "waiting")})
        vm = top.vm_status("vm1", reply(now="12:07"))  # the moment both the load and the grants are counted on
        self.assertEqual((vm.source, vm.parts), ({"state": "ok", "reason": None, "at": None},
                                                 {"load": part("bad_reply", "now"), "grants": part("bad_reply", "now"),
                                                  "waiting": GOOD}))

    def test_a_null_host_keeps_the_count_of_grants_and_fails_only_the_load(self):
        entry = top.document(shot(reply(host=None, grants=[grant()])), "/srv/runs")["vms"][0]
        self.assertEqual((entry["parts"]["load"], entry["load"], entry["active_grants"]),
                         (part("bad_reply", "host: null"), None, 1))

    def test_out_of_range_load_keeps_the_other_vm_and_parts(self):
        for invalid_host in (host(cores=10 ** 400), host(load1=1e308, cores=1)):
            with self.subTest(invalid_host=invalid_host):
                frame = shot(reply(host=invalid_host, grants=[grant()]), reply())
                broken, healthy = top.document(frame, "/r")["vms"]

                self.assertEqual(broken["parts"]["load"]["state"], "bad_reply")
                self.assertIsNone(broken["load"])
                self.assertEqual(broken["parts"]["grants"]["state"], "ok")
                self.assertEqual(healthy["load"]["cpu"], 1.1875)
                self.assertTrue(any(line.startswith("vm2 ") for line in topview.frame(frame, color=False)))


class PartsApartTest(unittest.TestCase):
    """Row 40: two VMs of equal sums, one with only its grants bad, the other with only its announcements bad."""

    def test_the_parts_tell_them_apart_and_each_block_names_its_own(self):
        bad_grants = reply(grants="?", waiting=[announced(key_hash=HASH_A, waited=30)])
        bad_waits = reply(grants=[grant(key_hash=HASH_B)], waiting="?")
        frame = shot(bad_grants, bad_waits, error("ssh_failed"))
        document = top.document(frame, "/srv/runs")
        self.assertEqual([entry["parts"] for entry in document["vms"][:2]], [
            {"load": GOOD, "grants": part("bad_reply", "grants"), "waiting": GOOD, "week": part("not_asked")},
            {"load": GOOD, "grants": GOOD, "waiting": part("bad_reply", "waiting"), "week": part("not_asked")}])
        self.assertEqual(frame.running["incomplete"], [("vm1", part("bad_reply", "grants"))])
        self.assertEqual([row["vm"] for row in frame.running["rows"]], ["vm2"])
        self.assertEqual(frame.waiting["incomplete"], ["vm1", "vm2"])
        self.assertEqual([(item["request_key_hash"], item["vms"]) for item in frame.waiting["items"]],
                         [(HASH_A, ["vm1"])])
        self.assertEqual([entry["vm"] for entry in document["grants"]], ["vm2"])


class WeekCacheTest(unittest.TestCase):
    """Row 41: each VM's week with its own moment, asked by the `status` of the same cycle."""

    def setUp(self):
        self.clock = Clock("2026-12-15T12:00:00Z")
        self.cache = top.WeekCache()

    def cycle(self, vms):
        for vm in vms:
            vm.weeks.clear()
        frame = top.cycle(vms, self.cache, self.clock)
        return frame, [vm.label for vm in vms if vm.weeks]

    def test_week_refresh_uses_cycle_start_and_ages_each_reply_at_frame_time(self):
        clock = self.clock
        status_delay = 0

        class TimedVm(Vm):
            def __init__(self, label, week_delay):
                super().__init__(label)
                self.week_delay = week_delay

            def status(self, owner, timeout=None):
                if self.label == "vm1":
                    clock.advance(status_delay)
                return super().status(owner, timeout)

            def week(self, first_day, timeout=None):
                clock.advance(self.week_delay)
                return super().week(first_day, timeout)

        def completed_calls(vms, call):
            # Both workers have finished by the time the polling code can read either future.
            finished = []
            for vm in vms:
                future = Future()
                future.set_result(call(vm, None))
                finished.append((vm, future))
            return finished, [], {}

        vms = [TimedVm("vm1", 2), TimedVm("vm2", 12)]
        with mock.patch.object(server, "call_all", side_effect=completed_calls):
            frame, asked = self.cycle(vms)
            self.assertEqual(asked, ["vm1", "vm2"])
            self.assertEqual(frame.at, "2026-12-15T12:00:14Z")
            self.assertEqual(frame.ages, {"vm1": 12, "vm2": 0})

            clock.advance(283)  # VM1's reply is 295 s old before the status poll and 305 s old after it.
            status_delay = 10
            frame, asked = self.cycle(vms)
            self.assertEqual(asked, [])
            self.assertEqual(frame.ages, {"vm1": 305, "vm2": 293})

            status_delay = 0
            self.assertEqual(self.cycle(vms)[1], ["vm1"])
            clock.advance(5)  # from t+309 to t+314, exactly 300 s after VM2's original answer
            self.assertEqual(self.cycle(vms)[1], ["vm2"])

    def test_yesterdays_week_is_not_displayed_when_a_poll_crosses_midnight(self):
        self.clock.wall = float(top.moment("2026-12-15T23:59:55Z"))
        clock = self.clock

        class LateVm(Vm):
            def week(self, first_day, timeout=None):
                clock.advance(6)
                return super().week(first_day, timeout)

        vm = LateVm("vm1")
        frame, asked = self.cycle([vm])
        self.assertEqual(asked, ["vm1"])
        self.assertEqual((frame.at, frame.week, frame.top), ("2026-12-16T00:00:01Z", None, None))
        vm.week_outcome = week_reply(dates=DATES[1:] + ["2026-12-16"], now="2026-12-16T00:00:07Z")
        frame, asked = self.cycle([vm])
        self.assertEqual((asked, vm.weeks), (["vm1"], ["2026-12-09"]))
        self.assertEqual(frame.week["days"][-1]["date"], "2026-12-16")

    def test_each_vm_is_asked_by_its_own_moment_and_both_on_a_new_date(self):
        vm1, vm2 = Vm("vm1"), Vm("vm2", week=error("ssh_failed", "ssh: down"))
        frame, asked = self.cycle([vm1, vm2])
        self.assertEqual((asked, vm1.weeks), (["vm1", "vm2"], ["2026-12-08"]))
        self.assertEqual(frame.week_sources["vm2"], {"state": "no_answer", "reason": "ssh: down", "at": None})
        vm2.week_outcome = week_reply()
        steps = [(120, ["vm2"]), (179, []), (1, ["vm1"]), (119, []), (1, ["vm2"])]  # t0+120, +299, +300, +419, +420
        for seconds, expected in steps:
            self.clock.advance(seconds)
            frame, asked = self.cycle([vm1, vm2])
            self.assertEqual(asked, expected, "at t0+%d" % (self.clock.mono - 5000))
            if not asked:  # not due: each VM's week is that of its last answer, by that answer's moment
                self.assertEqual(frame.week_sources, {label: {"state": "ok", "reason": None, "at": VM_NOW}
                                                      for label in ("vm1", "vm2")})
        self.clock.wall = float(top.moment("2026-12-16T00:00:05Z"))
        self.clock.mono += 10
        vm1.week_outcome = error("call_timeout", "no reply within 15 s")
        vm2.week_outcome = week_reply(dates=DATES[1:] + ["2026-12-16"], now="2026-12-16T00:00:05Z")
        frame, asked = self.cycle([vm1, vm2])
        self.assertEqual((asked, vm1.weeks, vm2.weeks), (["vm1", "vm2"], ["2026-12-09"], ["2026-12-09"]))
        self.assertEqual([entry["vm"] for entry in frame.week["vms"]], ["vm2"])  # vm1's old date is not shown
        self.assertEqual(frame.week["days"][-1]["date"], "2026-12-16")

    def test_a_status_without_the_feature_drops_the_data_and_its_return_asks_at_once(self):
        vm = Vm("vm1")
        self.cycle([vm])
        vm.status_outcome = reply(features=[name for name in ALL if name != "stats_week"])
        self.clock.advance(10)
        frame, asked = self.cycle([vm])
        self.assertEqual((asked, frame.week_sources["vm1"], frame.week),
                         ([], {"state": "too_old", "reason": "stats_week", "at": None}, None))
        vm.status_outcome = reply()
        self.clock.advance(10)
        frame, asked = self.cycle([vm])
        self.assertEqual((asked, frame.week_sources["vm1"]["state"]), (["vm1"], "ok"))

    def test_a_status_that_did_not_answer_asks_nothing_and_keeps_the_data_with_their_age(self):
        vm = Vm("vm1")
        self.cycle([vm])
        vm.status_outcome = error("ssh_failed")
        self.clock.advance(400)
        frame, asked = self.cycle([vm])
        self.assertEqual((asked, frame.week_sources["vm1"]["state"]), ([], "not_asked"))
        self.assertEqual(frame.week["vms"], [{"vm": "vm1", "at": VM_NOW, "age_seconds": 400.0}])
        self.assertEqual(top.document(frame, "/r")["vms"][0]["week_age_seconds"], 400.0)
        vm.status_outcome = reply()
        self.clock.advance(1)
        self.assertEqual(self.cycle([vm])[1], ["vm1"])

    def test_a_failed_request_keeps_the_data_tells_its_failure_and_asks_in_the_next_cycle(self):
        cases = [(error("state_corrupt"), {"state": "error", "reason": "state_corrupt", "at": None}),
                 (error("ssh_failed", "ssh: gone"), {"state": "no_answer", "reason": "ssh: gone", "at": None}),
                 (RuntimeError("boom"), {"state": "error", "reason": "RuntimeError", "at": None}),
                 ({"ok": True, "format": 1, "week": {"now": VM_NOW}}, {"state": "bad_reply", "reason": "capacity_cpu",
                                                                     "at": None})]
        for outcome, expected in cases:
            with self.subTest(expected["state"]):
                self.setUp()
                vm = Vm("vm1", week=week_reply(capacity=12))
                self.cycle([vm])
                self.clock.advance(300)
                vm.week_outcome = outcome
                frame, asked = self.cycle([vm])
                self.assertEqual((asked, frame.week_sources["vm1"]), (["vm1"], expected))
                self.assertEqual((frame.week["capacity_cpu"], frame.week["vms"][0]["age_seconds"]), (12, 300.0))
                vm.week_outcome = week_reply(capacity=16)
                self.clock.advance(1)
                frame, asked = self.cycle([vm])
                self.assertEqual((asked, frame.week["capacity_cpu"]), (["vm1"], 16))

    def test_an_answer_without_the_week_part_is_too_old_and_drops_the_data(self):
        vm = Vm("vm1")
        self.cycle([vm])
        vm.week_outcome = {"ok": True, "format": 1, "pool": {}}
        self.clock.advance(300)
        frame, _ = self.cycle([vm])
        self.assertEqual((frame.week_sources["vm1"], frame.week),
                         ({"state": "too_old", "reason": "stats_week", "at": None}, None))
        fresh = Vm("vm2", week={"ok": True, "format": 1, "pool": {}})  # no data before its first answer
        frame, _ = self.cycle([fresh])
        self.assertEqual((frame.week_sources["vm2"], frame.week),
                         ({"state": "too_old", "reason": "stats_week", "at": None}, None))

    def test_a_present_week_part_that_cannot_be_read_keeps_the_data_and_an_absent_one_drops_them(self):
        # rule "Week" 1 and protocol §3: an answer without the week part is a server too old, whose data go; a week
        # part present but null, or a day whose measured values contradict its coverage (a covered day has its
        # CPU·h and its wait, an uncovered one neither), is a bad reply, and the data of the last good answer stay
        def contradicted(index, **values):
            record = day(DATES[index], 2)
            record.update(values)
            return week_reply(days={index: record})

        def changed(change):
            answer = week_reply()
            change(answer["week"])
            return answer
        no_since = day(DATES[0])
        del no_since["since"]
        cases = [({"ok": True, "format": 1, "week": None}, "week"),
                 (contradicted(4, coverage={"state": "full", "reasons": None}), "days[4].coverage"),
                 (changed(lambda week: week["days"].__setitem__(0, 5)), "days"),
                 (week_reply(dates=DATES[1:] + ["2026-12-16"]), "days"),  # the week of another date
                 (week_reply(days={0: no_since}), "days[0].since"),
                 (changed(lambda week: week["top"].pop("since")), "top.since"),
                 (week_reply(projects=[("", 3)]), "top.projects[0].project"),
                 (contradicted(3, cpu_hours=None), "days[3].cpu_hours"),
                 (contradicted(2, wait=None), "days[2].wait"),
                 (contradicted(0, coverage={"state": "none", "reasons": ["before_data"]}), "days[0].cpu_hours"),
                 (contradicted(5, cpu_hours=None, wait=None, coverage={"state": "partial", "reasons": ["before_data"]}),
                  "days[5].cpu_hours")]
        for outcome, reason in cases:
            with self.subTest(reason=reason):
                self.setUp()
                vm = Vm("vm1", week=week_reply(capacity=12, days={1: day(DATES[1], 5)}))
                self.cycle([vm])
                self.clock.advance(300)
                vm.week_outcome = outcome
                frame, asked = self.cycle([vm])
                document = top.document(frame, "/r")
                self.assertEqual((asked, document["vms"][0]["sources"]["week"], document["vms"][0]["week_age_seconds"]),
                                 (["vm1"], {"state": "bad_reply", "reason": reason, "at": None}, 300.0))
                self.assertEqual((document["week"]["capacity_cpu"], document["week"]["days"][1]["cpu_hours"]), (12, 5))
                lines = topview.frame(frame, color=False)
                self.assertIn("1 of 1 VMs, oldest data 5 m old", "\n".join(lines))
                self.assertTrue(any(line.startswith("09.12") and line.endswith("5    —") for line in lines), lines)
        vm = Vm("vm1", week=week_reply(capacity=12, days={1: day(DATES[1], 5)}))
        self.setUp()
        self.cycle([vm])
        self.clock.advance(300)
        vm.week_outcome = {"ok": True, "format": 1}
        frame, _ = self.cycle([vm])
        document = top.document(frame, "/r")
        self.assertEqual((document["vms"][0]["sources"]["week"], document["vms"][0]["week_age_seconds"],
                          document["week"]), ({"state": "too_old", "reason": "stats_week", "at": None}, None, None))
        self.assertIn("unknown (0 of 1 VMs)", topview.frame(frame, color=False))

    def test_the_right_to_ask_is_the_whole_status_and_the_feature_not_its_parts(self):
        vm = Vm("vm1", status=reply(host=None, grants="?", waiting="?"))
        frame, asked = self.cycle([vm])
        self.assertEqual((asked, frame.week_sources["vm1"]["state"]), (["vm1"], "ok"))

    def test_exact_cpu_seconds_are_checked_before_a_week_is_used(self):
        for value, hours, expected in (("3600", 1.0, "ok"), ("1/" + "9" * 1022, 0.0, "ok"),
                                       (3600, 1.0, "bad_reply"), ("1/0", 1.0, "bad_reply"),
                                       ("1/" + "9" * 1023, 0.0, "bad_reply")):
            with self.subTest(value_type=type(value).__name__, expected=expected):
                self.setUp()
                answer = week_reply(projects=[("demo", hours)])
                answer["week"]["top"]["projects"][0]["cpu_seconds"] = value
                frame, _ = self.cycle([Vm("vm1", week=answer)])
                source = frame.week_sources["vm1"]
                self.assertEqual(source["state"], expected)
                self.assertEqual(source["reason"], "top.projects[0].cpu_seconds" if expected == "bad_reply" else None)

    def test_out_of_range_exact_cpu_seconds_leave_healthy_week_data(self):
        invalid = week_reply(projects=[("invalid", 1)])
        invalid["week"]["top"]["projects"][0]["cpu_seconds"] = "1" + "0" * 312
        healthy = week_reply(projects=[("demo", 2)])
        frame, _ = self.cycle([Vm("vm1", week=invalid), Vm("vm2", week=healthy)])

        self.assertEqual(frame.week_sources["vm1"]["state"], "bad_reply")
        self.assertEqual(frame.top["projects"], [{"project": "demo", "cpu_hours": 2}])

    def test_out_of_range_wait_distributions_leave_healthy_week_data(self):
        for wait in (distribution([[4, 1]], maximum=float("inf")),
                     dict(distribution(), n=1, max=60, geometric=[[100000, 1]])):
            with self.subTest(wait=wait):
                invalid = week_reply(days={7: day(TODAY, wait=wait)})
                healthy = week_reply(days={7: day(TODAY, wait=distribution([[7, 1]]))})
                frame = top.cycle([Vm("vm1", week=invalid), Vm("vm2", week=healthy)], top.WeekCache(), self.clock)

                self.assertEqual(frame.week_sources["vm1"]["state"], "bad_reply")
                self.assertEqual(frame.week["days"][7]["p95"], 7)


class WhoseTest(unittest.TestCase):
    """WHOSE from the owner: the agent of its last `name=value` pair, an agent CLI's session cut to its first 8
    characters with the CLI named, any other value whole."""

    def test_the_agent_is_the_last_pair_and_only_the_agent_clis_are_cut(self):
        table = {
            "me@box/claude=0123456789ab": ("me@box", [["claude", "0123456789ab"]], "01234567 (claude)"),
            "me@box/codex=abcdefghijkl": ("me@box", [["codex", "abcdefghijkl"]], "abcdefgh (codex)"),
            "me@box/grok=g1234567890x": ("me@box", [["grok", "g1234567890x"]], "g1234567 (grok)"),
            "me@box/kimi=k-123456789": ("me@box", [["kimi", "k-123456789"]], "k-123456 (kimi)"),
            "me@box/ci=job-42": ("me@box", [["ci", "job-42"]], "job-42"),
            "me@box/ci=job-1234567890": ("me@box", [["ci", "job-1234567890"]], "job-1234567890"),
            "me@box/claude=0123456789ab,BUILD_ID=worker-7": (
                "me@box", [["claude", "0123456789ab"], ["BUILD_ID", "worker-7"]], "worker-7"),
            "me@box/ci=job-42,codex=abcdefghijkl": (
                "me@box", [["ci", "job-42"], ["codex", "abcdefghijkl"]], "abcdefgh (codex)"),
            "me@box": ("me@box", [], "me@box"),
            "agent": ("agent", [], "agent"),
            "me@box/9x=job": ("me@box/9x=job", [], "me@box/9x=job"),  # not a label: no pairs, the owner whole
            "me/box/claude=0123456789ab": ("me/box", [["claude", "0123456789ab"]], "01234567 (claude)"),
        }
        for owner, (base, pairs, text) in table.items():
            with self.subTest(owner):
                parts = top.whose(owner)
                self.assertEqual(parts, {"base": base, "pairs": pairs, "agent": pairs[-1] if pairs else None,
                                         "text": text})

    def test_a_fingerprint_shows_its_first_8_digits(self):
        owner = "a-long-user@a-long-host/id-0123456789abcdef0123456789abcdef"
        self.assertEqual(top.whose(owner), {"base": "a-long-user@a-long-host", "pairs": None, "agent": None,
                                            "text": "id-01234567"})


class GrantRowsTest(unittest.TestCase):
    """Row 43: the state, durations by the VM's clock, `!`, yellow and REPO of a grant."""

    def entries(self, *grants, wall="2026-12-15T15:30:00Z"):
        frame = shot(reply(grants=grants), wall=wall)  # the client's clock is hours past the VM's
        return {entry["grant_id"]: entry for entry in top.document(frame, "/r")["grants"]}, frame

    def test_each_state_and_its_seconds_by_the_clock_of_its_vm(self):
        entries, _ = self.entries(grant("prep", state="offered", created=125),
                                  grant("run", state="running", started=400, created=500),
                                  grant("done", state="exited", started=900, created=950),
                                  grant("late", state="running", started=7000, overdue="lease"),
                                  grant("never", state="offered", created=1200, overdue="activation"),
                                  grant("fresh", state="offered", created=0), grant("now", started=0))
        self.assertEqual({name: (entry["state"], entry["seconds"], entry["overdue"])
                          for name, entry in entries.items()},
                         {"prep": ("prep", 125, None), "run": ("running", 400, None), "done": ("done", 900, None),
                          "late": ("overdue", None, "lease"), "never": ("overdue", None, "activation"),
                          "fresh": ("prep", 0, None), "now": ("running", 0, None)})

    def test_the_mark_comes_at_80_percent_of_a_known_timeout_of_a_running_grant(self):
        entries, _ = self.entries(grant("below", started=799, timeout=1000), grant("at", started=800, timeout=1000),
                                  grant("unknown", started=5000, timeout=None),
                                  grant("done", state="exited", started=900, timeout=1000),
                                  grant("prep", state="offered", created=900, timeout=1000))
        self.assertEqual({name: entry["timeout_warning"] for name, entry in entries.items()},
                         {"below": False, "at": True, "unknown": False, "done": False, "prep": False})

    def test_yellow_is_a_running_grant_past_an_hour_only(self):
        _, frame = self.entries(grant("hour", started=3600, owner="a/x=1"), grant("past", started=3601, owner="a/x=2"),
                                grant("done", state="exited", started=7200, owner="a/x=3"),
                                grant("prep", state="offered", created=7200, owner="a/x=4"))
        self.assertEqual({row["owner"]: row["long"] for row in frame.running["rows"]},
                         {"a/x=1": False, "a/x=2": True, "a/x=3": False, "a/x=4": False})

    def test_repo_is_the_last_part_without_git_and_the_json_keeps_every_grant(self):
        _, frame = self.entries(grant("a", repository="https://example.org/team/demo.git"),
                                grant("b", repository="https://example.org/team/demo.git"),
                                grant("c", repository=None, owner="b/x=1"),
                                grant("d", repository="git@example.org:team/tool", owner="c/x=1"))
        self.assertEqual({row["owner"]: (row["repo"], row["count"]) for row in frame.running["rows"]},
                         {"me@box/claude=0123456789ab": ("demo", 2), "b/x=1": (None, 1), "c/x=1": ("tool", 1)})
        document = top.document(frame, "/r")
        self.assertEqual([(entry["grant_id"], entry["repository"]) for entry in document["grants"]],
                         [("a", "https://example.org/team/demo.git"), ("b", "https://example.org/team/demo.git"),
                          ("c", None), ("d", "git@example.org:team/tool")])
        for repository, repo in (("git@example.org:tool.git", "tool"), ("https://example.org/team/demo/", "demo"),
                                 ("https://example.org/team/TeX/", "TeX"),
                                 ("https://example.org/team/project", "project"),
                                 ("https://example.org/team/.git", ".git")):
            with self.subTest(repository=repository):
                _, frame = self.entries(grant("a", repository=repository))
                self.assertEqual([row["repo"] for row in frame.running["rows"]], [repo])


class FoldTest(unittest.TestCase):
    """Row 44: the grants of one (VM, owner, project, kind, repository) are one row."""

    def rows(self, *answers):
        return shot(*answers).running["rows"]

    def test_each_dimension_of_the_key_alone_splits_the_row(self):
        base = dict(owner="me@box/claude=0123456789ab", project="demo", kind="unit",
                    repository="https://example.org/a/demo.git")
        one = self.rows(reply(grants=[grant("g1", cpu=2, memory=1000, **base),
                                      grant("g2", cpu=1.5, memory=500, **base)]))
        self.assertEqual([(row["count"], row["cpu"], row["memory_mib"]) for row in one], [(2, 3.5, 1500)])
        changes = {"owner": "me@box/claude=0123456789zz", "project": "other", "kind": "e2e",
                   "repository": "https://example.org/a/other.git"}
        for name, value in changes.items():
            with self.subTest(name):
                rows = self.rows(reply(grants=[grant("g1", cpu=2, memory=1000, **base),
                                               grant("g2", cpu=1.5, memory=500, **dict(base, **{name: value}))]))
                self.assertEqual(sorted((row["count"], row["cpu"], row["memory_mib"]) for row in rows),
                                 [(1, 1.5, 500), (1, 2, 1000)])
        with self.subTest("vm"):
            rows = self.rows(reply(grants=[grant("g1", **base)]), reply(grants=[grant("g2", **base)]))
            self.assertEqual([(row["vm"], row["count"]) for row in rows], [("vm1", 1), ("vm2", 1)])

    def test_the_same_short_repository_or_whose_does_not_fold(self):
        rows = self.rows(reply(grants=[grant("g1", repository="https://example.org/a/x.git"),
                                       grant("g2", repository="https://example.org/b/x.git")]))
        self.assertEqual([row["repo"] for row in rows], ["x", "x"])
        rows = self.rows(reply(grants=[grant("g1", owner="a/claude=12345678aaaa"),
                                       grant("g2", owner="b/claude=12345678bbbb")]))
        self.assertEqual([row["whose"]["text"] for row in rows], ["12345678 (claude)", "12345678 (claude)"])

    def test_the_parts_of_for_in_their_order(self):
        rows = self.rows(reply(grants=[grant("r1", started=100, timeout=1000), grant("r2", started=300, timeout=None),
                                       grant("d1", state="exited", started=200),
                                       grant("p1", state="offered", created=50),
                                       grant("p2", state="offered", created=70),
                                       grant("o1", state="running", started=9000, overdue="lease")]))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["count"], row["started"], row["done"], row["prep"], row["prep_seconds"], row["overdue"]),
                         (6, [100, 300], 1, 2, [50, 70], 1))
        prep_only = self.rows(reply(grants=[grant("p1", state="offered", created=50),
                                            grant("p2", state="offered", created=70)]))[0]
        self.assertEqual((prep_only["started"], prep_only["prep"], prep_only["prep_seconds"]), (None, 2, [50, 70]))
        overdue_only = self.rows(reply(grants=[grant("o1", overdue="activation", state="offered")]))[0]
        self.assertEqual((overdue_only["started"], overdue_only["prep"], overdue_only["overdue"]), (None, 0, 1))

    def test_yellow_and_the_mark_of_a_row_come_from_any_running_grant(self):
        row = self.rows(reply(grants=[grant("r1", started=100, timeout=None), grant("r2", started=3700, timeout=4000),
                                      grant("d1", state="exited", started=9000, timeout=1000)]))[0]
        self.assertEqual((row["long"], row["warning"]), (True, True))
        row = self.rows(reply(grants=[grant("r1", started=100, timeout=None),
                                      grant("d1", state="exited", started=9000, timeout=1000)]))[0]
        self.assertEqual((row["long"], row["warning"]), (False, False))


class OrderTest(unittest.TestCase):
    """Row 45: the order of RUNNING NOW, and unknown apart from empty."""

    def test_cpu_then_vm_then_the_longest_then_overdue_last_then_names(self):
        frame = shot(reply(grants=[grant("small", cpu=1, owner="o/x=small"),
                                   grant("short", cpu=4, started=100, owner="o/x=short"),
                                   grant("long", cpu=4, started=900, owner="o/x=long"),
                                   grant("prep", cpu=4, state="offered", created=950, owner="o/x=prep"),
                                   grant("late", cpu=4, state="running", started=99999, overdue="lease",
                                         owner="o/x=late"),
                                   grant("b", cpu=4, started=100, project="b", owner="o/x=short"),
                                   grant("k", cpu=4, started=100, kind="e2e", owner="o/x=short"),
                                   grant("n", cpu=4, started=100, kind=None, owner="o/x=short")]),
                     reply(grants=[grant("vm2", cpu=4, started=99999, owner="o/x=other")]))
        self.assertEqual([(row["vm"], row["owner"], row["project"], row["kind"]) for row in frame.running["rows"]],
                         [("vm1", "o/x=prep", "demo", "unit"), ("vm1", "o/x=long", "demo", "unit"),
                          ("vm1", "o/x=short", "b", "unit"), ("vm1", "o/x=short", "demo", None),
                          ("vm1", "o/x=short", "demo", "e2e"), ("vm1", "o/x=short", "demo", "unit"),
                          ("vm1", "o/x=late", "demo", "unit"), ("vm2", "o/x=other", "demo", "unit"),
                          ("vm1", "o/x=small", "demo", "unit")])

    def test_ties_of_everything_else_go_by_repository_then_owner(self):
        rows = shot(reply(grants=[grant("1", owner="z/x=1", repository="r2"),
                                  grant("2", owner="a/x=1", repository="r2"),
                                  grant("3", owner="z/x=1", repository="r1"),
                                  grant("4", owner="z/x=1", repository=None)])).running["rows"]
        self.assertEqual([(row["repository"], row["owner"]) for row in rows],
                         [(None, "z/x=1"), ("r1", "z/x=1"), ("r2", "a/x=1"), ("r2", "z/x=1")])

    def test_unknown_is_none_and_empty_is_a_list(self):
        unknown = shot(reply(grants="?"), reply(features=["stats"]), error("ssh_failed")).running
        self.assertEqual(unknown, {"rows": None, "incomplete": [("vm1", part("bad_reply", "grants")),
                                                                ("vm2", part("too_old", "pool_status"))]})
        empty = shot(reply(), reply(grants="?")).running
        self.assertEqual(empty, {"rows": [], "incomplete": [("vm2", part("bad_reply", "grants"))]})


class WaitingTest(unittest.TestCase):
    """Row 46: one item per (owner, request key hash), hidden by a live grant of the pair anywhere in the pool."""

    def test_one_pair_seen_on_three_vms_is_one_item_with_the_longest_wait(self):
        frame = shot(reply(waiting=[announced(waited=10)]), reply(waiting=[announced(waited=30)]),
                     reply(waiting=[announced(waited=20)]))
        self.assertEqual([(item["waited_seconds"], item["vms"]) for item in frame.waiting["items"]],
                         [(30, ["vm1", "vm2", "vm3"])])

    def test_two_hashes_of_one_owner_are_two_items_the_longest_first(self):
        frame = shot(reply(waiting=[announced(key_hash=HASH_A, waited=10), announced(key_hash=HASH_B, waited=90)]))
        self.assertEqual([(item["request_key_hash"], item["waited_seconds"]) for item in frame.waiting["items"]],
                         [(HASH_B, 90), (HASH_A, 10)])

    def test_a_grant_of_the_pair_on_another_vm_hides_it_and_another_owner_does_not(self):
        frame = shot(reply(waiting=[announced(owner="me/x=1", key_hash=HASH_A),
                                    announced(owner="you/x=1", key_hash=HASH_A, waited=5)]),
                     reply(grants=[grant(owner="me/x=1", key_hash=HASH_A)]))
        self.assertEqual([item["owner"] for item in frame.waiting["items"]], ["you/x=1"])

    def test_incomplete_names_every_vm_whose_announcements_may_lack_some(self):
        frame = shot(reply(waiting=[announced()]), reply(incomplete=True), reply(waiting="?"), reply(grants="?"),
                     reply(features=["stats", "pool_status"]), error("ssh_failed"))
        self.assertEqual(frame.waiting["incomplete"], ["vm2", "vm3", "vm4", "vm5"])
        self.assertEqual(len(frame.waiting["items"]), 1)

    def test_unknown_without_a_vm_of_good_announcements(self):
        frame = shot(reply(waiting="?"), reply(features=["stats"]))
        self.assertEqual(frame.waiting, {"items": None, "incomplete": ["vm1", "vm2"]})
        self.assertEqual(shot(reply()).waiting, {"items": [], "incomplete": []})

    def test_a_fractional_cpu_is_kept(self):
        item = shot(reply(waiting=[announced(cpu=1.234)])).waiting["items"][0]
        self.assertEqual((item["cpu"], item["project"], item["kind"], item["memory_mib"], item["disk_mib"]),
                         (1.234, "demo", "unit", 1024, 2048))

    def test_the_same_wait_disappears_at_expiry_and_returns_after_the_next_write(self):
        fixture = Path(__file__).with_name("fixtures") / "wait-timeline.json"
        timeline = json.loads(fixture.read_text(encoding="utf-8"))
        owner = timeline["owner"]
        key = hashlib.sha256((owner + "\0" + timeline["request_key"]).encode()).hexdigest()
        vm, cache, clock = Vm("vm1"), top.WeekCache(), Clock(VM_NOW)
        for elapsed, waited in timeline["observations"]:
            with self.subTest(elapsed=elapsed):
                clock.wall = VM_EPOCH + elapsed
                clock.mono = 5000 + elapsed
                entries = [] if waited is None else [
                    dict(announced(owner=owner, key_hash=key, waited=waited), started_at=VM_NOW)]
                vm.status_outcome = reply(features=["pool_status", "wait_announce"], waiting=entries,
                                          now=server.utc_moment(clock.wall))
                frame = top.cycle([vm], cache, clock)
                items = top.document(frame, "/r")["waiting"]["items"]
                if waited is None:
                    self.assertEqual(items, [])
                else:
                    [item] = items
                    self.assertEqual((item["owner"], item["request_key_hash"], item["waited_seconds"], item["vms"]),
                                     (owner, key, waited, ["vm1"]))


def shown(*weeks, today=TODAY):
    """[(label, WeekData)] of `stats --week` answers taken for `today`."""
    return [("vm%d" % index, top.WeekData(answer["week"], today, 0.0)) for index, answer in enumerate(weeks, 1)]


class WeekViewTest(unittest.TestCase):
    """Row 47: WEEK over the VMs with data of today."""

    def test_the_8_dates_end_today(self):
        week, _ = top.week_view(shown(week_reply()), TODAY, 1)
        self.assertEqual([entry["date"] for entry in week["days"]], DATES)

    def test_unknown_partial_and_empty_days(self):
        week, _ = top.week_view(shown(
            week_reply(days={0: day(DATES[0], state="none"), 1: day(DATES[1], state="none"),
                             2: day(DATES[2], 3.5, state="partial", reasons=["before_data"])}),
            week_reply(days={0: day(DATES[0], state="none"), 1: day(DATES[1], 2.25)})), TODAY, 2)
        days = week["days"]
        self.assertEqual([(d["cpu_hours"], d["incomplete"], d["p95"]) for d in days[:4]],
                         [(None, True, None), (2.25, True, None), (3.5, True, None), (0, False, None)])
        self.assertIsNone(days[0]["wait"])
        self.assertEqual(days[3]["wait"]["n"], 0)

    def test_the_p95_of_the_pool_is_the_nearest_rank_of_the_merged_distribution(self):
        # vm1: 16 × 1 s and 4 s (p95 4); vm2: 7 s (p95 7); vm3: 11, 12 and 15 s (p95 15). The pool's 21 values:
        # rank ceil(0.95 × 21) = 20 is 12 s, the p95 of none of them, nor their largest or their mean.
        week, _ = top.week_view(shown(
            week_reply(days={7: day(TODAY, 1, wait=distribution([[1, 16], [4, 1]]))}),
            week_reply(days={7: day(TODAY, 1, wait=distribution([[7, 1]]))}),
            week_reply(days={7: day(TODAY, 1, wait=distribution([[11, 1], [12, 1], [15, 1]]))})), TODAY, 3)
        self.assertEqual((week["days"][7]["p95"], week["days"][7]["wait"]["n"], week["days"][7]["cpu_hours"]),
                         (12, 21, 3))

    def test_week_p95_keeps_large_exact_counts_and_healthy_vm_data(self):
        scale = 10 ** 308
        vms = [Vm("vm1", week=week_reply(days={7: day(TODAY, 1, wait=distribution(
            [[2, 19 * scale], [9, scale - 1]]))})),
            Vm("vm2", week=week_reply(days={7: day(TODAY, 3, wait=distribution([[9, 1]]))}))]

        frame = top.cycle(vms, top.WeekCache(), Clock())
        entry = top.document(frame, "/r")["week"]["days"][7]

        self.assertEqual((entry["p95"], entry["wait"]["n"], entry["cpu_hours"]), (2, 20 * scale, 4))

    def test_the_capacity_and_the_sums_count_only_the_vms_shown(self):
        cache = top.WeekCache()
        for label, capacity, hours, date in (("vm1", 8, 1_000_000_000.000001, TODAY),
                                             ("vm2", 16, 0.000001, TODAY),
                                             ("vm3", 32, 100, "2026-12-14")):
            cache.data[label] = top.WeekData(week_reply(capacity=capacity, days={7: day(TODAY, hours)})["week"],
                                             date, 0.0)
        week, _ = top.week_view(cache.shown(["vm1", "vm2", "vm3"], TODAY), TODAY, 3)
        self.assertEqual((week["capacity_cpu"], week["days"][7]["cpu_hours"], week["of"],
                          [entry["vm"] for entry in week["vms"]]), (24, 1_000_000_000.000002, 3, ["vm1", "vm2"]))

    def test_week_capacity_keeps_the_finite_limits(self):
        for limit in (sys.float_info.max, -sys.float_info.max):
            with self.subTest(limit=limit):
                reply = week_reply(capacity=limit / 2)

                week, _ = top.week_view(shown(reply, reply), TODAY, 2)

                self.assertEqual(week["capacity_cpu"], limit)

    def test_week_capacity_and_bars_survive_signed_intermediate_overflow(self):
        for capacities in ((1e308, 1e308, -1e308), (1e308, -1e308, 1e308), (-1e308, 1e308, 1e308)):
            with self.subTest(capacities=capacities):
                vms = [Vm("vm%d" % index, week=week_reply(capacity=capacity, days=days))
                       for index, (capacity, days) in enumerate(zip(capacities, ({7: day(TODAY, 1e308)}, {}, {})), 1)]
                frame = top.cycle(vms, top.WeekCache(), Clock())
                self.assertEqual(top.document(frame, "/r")["week"]["capacity_cpu"], 1e308)
                self.assertEqual(topview.week_lines(frame)[8].split()[1], "█" + "░" * 19)

    def test_week_keeps_a_whole_capacity_beyond_float_precision(self):
        vms = [Vm("vm1", week=week_reply(capacity=2 ** 53)), Vm("vm2", week=week_reply(capacity=1))]
        frame = top.cycle(vms, top.WeekCache(), Clock())
        self.assertEqual(top.document(frame, "/r")["week"]["capacity_cpu"], 2 ** 53 + 1)

    def test_week_overflow_leaves_other_measurements_available(self):
        for capacity, hours, total_capacity, total_hours in (
                (8, 1e308, 16, None),
                (1e308, 2, None, 4)):
            with self.subTest(capacity=capacity, hours=hours):
                reply = week_reply(capacity=capacity, days={
                    6: day(DATES[6], 3),
                    7: day(TODAY, hours, wait=distribution([[7, 1]])),
                })
                frame = top.cycle([Vm("vm1", week=reply), Vm("vm2", week=reply)], top.WeekCache(), Clock())
                week = top.document(frame, "/r")["week"]

                self.assertEqual(week["capacity_cpu"], total_capacity)
                self.assertEqual(week["days"][6]["cpu_hours"], 6)
                self.assertEqual(week["days"][7]["cpu_hours"], total_hours)
                self.assertEqual(week["days"][7]["p95"], 7)
                self.assertEqual([vm["vm"] for vm in week["vms"]], ["vm1", "vm2"])

                today = topview.week_lines(frame)[8].split()
                self.assertEqual(today, ["15.12", "?" if total_hours is None else "4", "7", "s"])

    def test_no_vm_shown_is_unknown_not_zero(self):
        self.assertEqual(top.week_view([], TODAY, 3), (None, None))
        document = top.document(shot(reply(features=["stats"])), "/r")
        self.assertEqual((document["week"], document["top"]), (None, None))


class TopViewTest(unittest.TestCase):
    """Row 48: TOP 7 DAYS sums every VM's full list before it takes five."""

    def test_out_of_range_pool_totals_leave_the_other_projects_in_rank_order(self):
        for exact in (False, True):
            with self.subTest(exact=exact):
                first = week_reply(projects=[("out-of-range", 1e308), ("zeta", 1), ("alpha", 3)])
                second = week_reply(projects=[("out-of-range", 1e308), ("zeta", 2)])
                if exact:
                    for answer in (first, second):
                        answer["week"]["top"]["projects"][0]["cpu_seconds"] = "36" + "0" * 310

                vms = [Vm("vm1", week=first), Vm("vm2", week=second)]
                frame = top.cycle(vms, top.WeekCache(), Clock())
                ranking = top.document(frame, "/r")["top"]

                self.assertEqual(ranking["projects"], [{"project": "alpha", "cpu_hours": 3},
                                                       {"project": "zeta", "cpu_hours": 3}])
                self.assertTrue(ranking["incomplete"])
                self.assertEqual([vm["vm"] for vm in ranking["vms"]], ["vm1", "vm2"])

    def test_exact_contributions_at_the_display_limit_keep_the_project_ranked(self):
        half_limit_seconds = int(sys.float_info.max) * 1800
        weeks = [week_reply(projects=[("boundary", 1), ("normal", 10)]),
                 week_reply(projects=[("boundary", 1)])]
        for answer in weeks:
            answer["week"]["top"]["projects"][0]["cpu_seconds"] = str(half_limit_seconds)
        frame = top.cycle([Vm("vm1", week=weeks[0]), Vm("vm2", week=weeks[1])], top.WeekCache(), Clock())

        ranking = top.document(frame, "/r")["top"]

        self.assertEqual(ranking["projects"], [{"project": "boundary", "cpu_hours": sys.float_info.max},
                                               {"project": "normal", "cpu_hours": 10}])
        self.assertFalse(ranking["incomplete"])

    def test_exact_contributions_preserve_ties_and_tiny_projects(self):
        first = week_reply(projects=[("zeta", 1.000556), ("alpha", 2.001111), ("tiny", 0.0)])
        second = week_reply(projects=[("zeta", 1.000556)])
        for reply, seconds in ((first, ["3602", "7204", "1/1000"]), (second, ["3602"])):
            for entry, contribution in zip(reply["week"]["top"]["projects"], seconds):
                entry["cpu_seconds"] = contribution
        _, ranking = top.week_view(shown(first, second), TODAY, 2)
        self.assertEqual([(p["project"], p["cpu_hours"]) for p in ranking["projects"]],
                         [("alpha", 2.001111), ("zeta", 2.001111), ("tiny", 0.0)])

    def test_the_leader_of_the_pool_below_the_hundredth_place_of_every_vm_is_first(self):
        weeks = []
        for index in (1, 2, 3):
            projects = [("c%d-%03d" % (index, n), 10) for n in range(100)] + [("leader", 9), ("second", 4)]
            weeks.append(week_reply(projects=projects, top_since="2026-12-08T12:0%d:00Z" % index,
                                    top_until="2026-12-15T12:0%d:00Z" % index))
        _, ranking = top.week_view(shown(*weeks), TODAY, 3)
        self.assertEqual(ranking["projects"], [{"project": "leader", "cpu_hours": 27}, {"project": "second",
                                                                                       "cpu_hours": 12},
                                               {"project": "c1-000", "cpu_hours": 10},
                                               {"project": "c1-001", "cpu_hours": 10},
                                               {"project": "c1-002", "cpu_hours": 10}])
        self.assertFalse(ranking["incomplete"])
        frame = shot(reply())
        frame.week, frame.top = top.week_view(shown(*weeks), TODAY, 3)
        document = json.loads(json.dumps(top.document(frame, "/r")))
        self.assertEqual(document["top"]["vms"][1], {
            "vm": "vm2", "since": "2026-12-08T12:02:00Z", "until": "2026-12-15T12:02:00Z",
            "projects": [{"project": "leader", "cpu_hours": 9}, {"project": "second", "cpu_hours": 4}]})
        self.assertEqual(document["top"]["vms"][0]["projects"],
                         [{"project": "leader", "cpu_hours": 9}, {"project": "second", "cpu_hours": 4},
                          {"project": "c1-000", "cpu_hours": 10}, {"project": "c1-001", "cpu_hours": 10},
                          {"project": "c1-002", "cpu_hours": 10}])

    def test_fewer_than_five_none_and_an_incomplete_window(self):
        _, few = top.week_view(shown(week_reply(projects=[("b", 2), ("a", 2), ("c", 5), ("z", 0), ("half", 0.25)])),
                               TODAY, 1)
        self.assertEqual(few["projects"], [{"project": "c", "cpu_hours": 5}, {"project": "a", "cpu_hours": 2},
                                           {"project": "b", "cpu_hours": 2}, {"project": "half", "cpu_hours": 0.25}])
        _, empty = top.week_view(shown(week_reply()), TODAY, 1)
        self.assertEqual((empty["projects"], empty["incomplete"]), ([], False))
        _, partial = top.week_view(shown(week_reply(), week_reply(top_state="partial", top_reasons=["skipped_lines"])),
                                   TODAY, 2)
        self.assertTrue(partial["incomplete"])

    def test_equal_totals_at_fifth_place_are_ranked_by_name_at_wire_precision(self):
        first = week_reply(projects=[("leader", 9), ("runner-up", 8), ("third", 7), ("fourth", 6), ("b", 0.1)])
        second = week_reply(projects=[("a", 0.3), ("b", 0.2)])
        vms = [Vm("vm1", week=first), Vm("vm2", week=second)]
        frame = top.cycle(vms, top.WeekCache(), Clock())
        ranking = top.document(frame, "/r")["top"]
        self.assertEqual([row["project"] for row in ranking["projects"]],
                         ["leader", "runner-up", "third", "fourth", "a"])
        self.assertEqual(ranking["projects"][-1]["cpu_hours"], 0.3)
        self.assertEqual([row["project"] for row in ranking["vms"][0]["projects"]],
                         ["leader", "runner-up", "third", "fourth"])
        self.assertEqual(ranking["vms"][1]["projects"], [{"project": "a", "cpu_hours": 0.3}])


class DocumentTest(unittest.TestCase):
    """Row 49: the `--json` document of `progon top`, field by field."""

    def frame(self):
        clock = Clock("2026-12-15T12:00:30Z")
        cache = top.WeekCache()
        vm1 = Vm("vm1", reply(grants=[grant()], waiting=[announced(owner="you/kimi=k-123456789", key_hash=HASH_B)],
                              room_disk=0, draining={"reason": "upgrade", "since": at(60)}),
                 week_reply(days={6: day(DATES[6], 1.5, state="partial", reasons=["history_month_missing"])},
                            top_state="partial", top_reasons=["before_data"]))
        vm2 = Vm("vm2", reply(features=["stats", "repository"], active=2))
        vm3 = Vm("vm3", error("ssh_failed", "ssh: down"))
        return top.cycle([vm1, vm2, vm3], cache, clock)

    def test_the_vms_with_their_sources_parts_load_and_week(self):
        document = json.loads(json.dumps(top.document(self.frame(), "/srv/runs")))
        self.assertEqual((document["format"], document["at"], document["root"]), (1, "2026-12-15T12:00:30Z",
                                                                                   "/srv/runs"))
        self.assertEqual([entry["vm"] for entry in document["vms"]], ["vm1", "vm2", "vm3"])
        vm1, vm2, vm3 = document["vms"]
        self.assertEqual(vm1["sources"], {"status": {"state": "ok", "reason": None, "at": VM_NOW},
                                          "week": {"state": "ok", "reason": None, "at": VM_NOW}})
        self.assertEqual(vm1["parts"], {"load": GOOD, "grants": GOOD, "waiting": GOOD, "week": GOOD})
        self.assertEqual(vm1["load"], {"load1": 9.5, "cores": 8, "cpu": 1.1875, "memory_total_mib": 32768,
                                       "memory_available_mib": 12288.5, "disk_total_mib": 512000,
                                       "disk_free_mib": 200000.25, "disk_available_mib": 174400.75,
                                       "disk_room_mib": 0, "disk_short": True, "drained": True})
        self.assertEqual((vm1["active_grants"], vm1["waiting_incomplete"], vm1["week_age_seconds"]), (1, False, 0.0))
        self.assertEqual(vm1["week_coverage"], {"days": {DATES[6]: ["history_month_missing"]},
                                                "top": ["before_data"]})
        self.assertEqual(vm2["sources"]["week"], {"state": "too_old", "reason": "stats_week", "at": None})
        self.assertEqual((vm2["active_grants"], vm2["load"], vm2["waiting_incomplete"], vm2["week_age_seconds"],
                          vm2["week_coverage"]), (2, None, None, None, None))
        self.assertEqual(vm3["sources"], {"status": {"state": "no_answer", "reason": "ssh: down", "at": None},
                                          "week": {"state": "not_asked", "reason": None, "at": None}})
        down = part("no_answer", "ssh: down")
        self.assertEqual(vm3["parts"], {"load": down, "grants": down, "waiting": down, "week": part("not_asked")})
        self.assertEqual((vm3["active_grants"], vm3["load"]), (None, None))

    def test_the_disk_mark_is_room_at_or_below_zero_only(self):
        for room, short in ((0, True), (-5, True), (1, False)):
            with self.subTest(room=room):
                load = top.document(shot(reply(room_disk=room)), "/r")["vms"][0]["load"]
                self.assertEqual((load["disk_short"], load["drained"]), (short, False))

    def test_a_grant_and_a_waiting_item_carry_exactly_their_fields(self):
        document = json.loads(json.dumps(top.document(self.frame(), "/srv/runs")))
        self.assertEqual(document["grants"], [{
            "vm": "vm1", "owner": "me@box/claude=0123456789ab",
            "whose": {"base": "me@box", "pairs": [["claude", "0123456789ab"]], "agent": ["claude", "0123456789ab"],
                      "text": "01234567 (claude)"},
            "grant_id": "g1", "project": "demo", "repository": "https://example.org/team/demo.git", "kind": "unit",
            "state": "running", "overdue": None, "timeout_warning": False, "cpu": 2, "memory_mib": 2048,
            "created_at": at(700), "started_at": at(600), "seconds": 600}])
        self.assertEqual(document["waiting"], {"items": [{
            "owner": "you/kimi=k-123456789",
            "whose": {"base": "you", "pairs": [["kimi", "k-123456789"]], "agent": ["kimi", "k-123456789"],
                      "text": "k-123456 (kimi)"},
            "project": "demo", "kind": "unit", "request_key_hash": HASH_B, "cpu": 1.5, "memory_mib": 1024,
            "disk_mib": 2048, "waited_seconds": 60, "vms": ["vm1"]}], "incomplete": ["vm2"]})

    def test_the_week_and_top_of_the_document(self):
        document = json.loads(json.dumps(top.document(self.frame(), "/srv/runs")))
        self.assertEqual((document["week"]["capacity_cpu"], document["week"]["of"], document["week"]["vms"]),
                         (8, 3, [{"vm": "vm1", "at": VM_NOW, "age_seconds": 0.0}]))
        self.assertEqual(document["week"]["days"][6], {"date": DATES[6], "cpu_hours": 1.5, "incomplete": True,
                                                       "wait": {"n": 0, "max": None, "exact": [], "geometric": [],
                                                                "exact_limit": 20, "alpha": 0.05}, "p95": None})
        self.assertEqual(document["top"], {"projects": [], "incomplete": True, "vms": [
            {"vm": "vm1", "since": "2026-12-08T12:07:00Z", "until": VM_NOW, "projects": []}]})

    def test_unknown_is_null_apart_from_zero_and_empty(self):
        unknown = top.document(shot(reply(grants="?", waiting="?")), "/r")
        self.assertEqual((unknown["grants"], unknown["waiting"]), (None, {"items": None, "incomplete": ["vm1"]}))
        empty = top.document(shot(reply()), "/r")
        self.assertEqual((empty["grants"], empty["waiting"], empty["vms"][0]["active_grants"]),
                         ([], {"items": [], "incomplete": []}, 0))

    def test_the_two_forms_of_a_pool_that_did_not_answer(self):
        frame = shot(error("ssh_failed", "ssh: down"), error("state_corrupt"))
        self.assertFalse(frame.answered)
        lost = json.loads(json.dumps(top.document(frame, "/r", one_shot_lost=True)))
        self.assertEqual((lost["format"], lost["at"], lost["root"]), (1, "2026-12-15T12:00:00Z", "/r"))
        self.assertEqual({key: lost[key] for key in ("grants", "waiting", "week", "top")},
                         {"grants": None, "waiting": None, "week": None, "top": None})
        self.assertEqual([entry["sources"]["status"]["state"] for entry in lost["vms"]], ["no_answer", "error"])
        self.assertEqual(lost["vms"][1]["parts"]["grants"], part("error", "state_corrupt"))
        watched = top.document(frame, "/r")
        self.assertEqual((watched["grants"], watched["waiting"]), (None, {"items": None, "incomplete": []}))


class WaitingFramesTest(unittest.TestCase):
    """Row 72: what a watcher sees of one wait over the frames, by the copies the VMs still hold."""

    def items(self, *answers):
        return [(item["waited_seconds"], item["vms"]) for item in shot(*answers).waiting["items"]]

    def test_a_wait_through_expiry_return_grant_and_a_late_copy(self):
        frames = [
            ((reply(waiting=[announced(waited=50)]), reply(waiting=[announced(waited=40)]), reply()),
             [(50, ["vm1", "vm2"])]),
            ((reply(), reply(waiting=[announced(waited=45)]), reply()), [(45, ["vm2"])]),  # vm1's copy expired
            ((reply(), reply(), reply()), []),  # the last copy expired: a gap
            ((reply(), reply(), reply(waiting=[announced(waited=70)])), [(70, ["vm3"])]),  # the same start again
            ((reply(grants=[grant()]), reply(), reply(waiting=[announced(waited=75)])), []),  # granted: hidden
            ((reply(), reply(waiting=[announced(waited=80)]), reply()), [(80, ["vm2"])]),  # released, a late copy
        ]
        for index, (answers, expected) in enumerate(frames, 1):
            with self.subTest(frame=index):
                self.assertEqual(self.items(*answers), expected)



class DiskRefusalTest(unittest.TestCase):
    """`vms[].disk_refusal`: the VM's last refusal for disk with its age by the VM's clock; null from an older server
    or a field that cannot be read."""

    def entry(self, **changes):
        return top.document(shot(reply(**changes), wall=VM_NOW), "/r")["vms"][0]["disk_refusal"]

    def test_the_last_refusal_with_its_age(self):
        self.assertEqual(self.entry(disk_refusal={"code": "insufficient_disk", "at": "2026-12-15T11:00:00Z",
                                                  "fs": "root", "available_mib": 100, "required_mib": 6144,
                                                  "alert": "logged"}),
                         {"code": "insufficient_disk", "at": "2026-12-15T11:00:00Z", "fs": "root",
                          "available_mib": 100, "required_mib": 6144, "alert": "logged", "age_seconds": 4020})

    def test_none_an_older_server_and_an_unreadable_field_are_null(self):
        self.assertIsNone(self.entry())
        self.assertIsNone(self.entry(disk_refusal=None))
        for bad in ("x", {"code": "insufficient_disk"}, {"code": 1, "at": VM_NOW}, {"code": "c", "at": "yesterday"}):
            with self.subTest(bad=bad):
                self.assertIsNone(self.entry(disk_refusal=bad))

    def test_unreadable_numbers_are_null_and_a_vm_without_now_has_no_age(self):
        refusal = self.entry(disk_refusal={"code": "image_disk_full", "at": VM_NOW, "available_mib": "x",
                                           "required_mib": True, "fs": 3}, now=None)
        self.assertEqual((refusal["available_mib"], refusal["required_mib"], refusal["fs"], refusal["alert"],
                          refusal["age_seconds"]), (None, None, None, None, None))


if __name__ == "__main__":
    unittest.main()
