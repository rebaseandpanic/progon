"""Admission (protocol §4): room = measured free - reserve - startup debt - CPU floor debt; disk also minus unused
budgets."""

import unittest

from progon_server import admission, store
from progon_server.config import Reserve
from progon_server.errors import ProgonError
from tests.support import host_sample

NOW = 1_800_000_000.0
RESERVE = Reserve(cpu=2.0, memory_mib=4096, disk_mib=5120)
FLOOR = 0.5  # server.toml's default cpu_floor


def grant(gid, state="offered", cpu=4.0, memory_mib=2048, disk_mib=2048, started_ago=None, number=0):
    return {"grant_id": gid, "state": state, "cpu": cpu, "memory_mib": memory_mib, "disk_mib": disk_mib,
            "task": "task-%d" % number, "created_at": store.iso(NOW - 1000 + number),
            "started_at": store.iso(NOW - started_ago) if started_ago is not None else None,
            "workdir": "/nonexistent"}


class RoomTest(unittest.TestCase):
    def test_unstarted_grant_counts_its_full_budget_as_debt(self):
        sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
        sample.workdir_mib = {"g1": 548}
        room = admission.room(sample, [grant("g1")], RESERVE, NOW, FLOOR)
        self.assertEqual(room, {"cpu": 7.0, "memory_mib": 23856, "disk_mib": 93380})

    def test_grant_past_its_startup_window_counts_at_least_its_cpu_floor(self):
        # free CPU 16 - 3 busy - 2 reserved = 11; the 4-CPU grant owes 4 × floor less what it measurably uses,
        # nothing of its memory
        for floor, usage, cpu in ((0.0, None, 11.0), (0.5, None, 9.0), (0.5, {"cpu": 0.5, "memory_mib": 100}, 9.5),
                                  (0.5, {"cpu": 2.0, "memory_mib": 100}, 11.0),
                                  (0.5, {"cpu": 3.5, "memory_mib": 100}, 11.0), (1.0, None, 7.0)):
            with self.subTest(floor=floor, usage=usage):
                sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
                sample.workdir_mib = {"g1": 2048}
                if usage is not None:
                    sample.own_usage = {"g1": usage}
                room = admission.room(sample, [grant("g1", state="running", started_ago=120)], RESERVE, NOW, floor)
                self.assertEqual(room, {"cpu": cpu, "memory_mib": 25904, "disk_mib": 94880})

    def test_a_grant_whose_run_exited_keeps_no_cpu_floor(self):
        # its run takes no more CPU: past the startup window it owes no CPU, as before the floor; its disk stays
        sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
        sample.workdir_mib = {"g1": 2048}
        room = admission.room(sample, [grant("g1", state="exited", started_ago=120)], RESERVE, NOW, 1.0)
        self.assertEqual(room, {"cpu": 11.0, "memory_mib": 25904, "disk_mib": 94880})

    def test_a_grant_held_at_its_floor_refuses_a_request_the_measured_idle_cpu_would_let_in(self):
        # 8 cores, 1 busy, 1 reserved: 6 measured free; a quiet 8-CPU grant past its window keeps 4 of them
        sample = host_sample(cpu_total=8, cpu_busy=1)
        sample.own_usage = {"g1": {"cpu": 0.2, "memory_mib": 100}}
        quiet = [grant("g1", state="running", cpu=8.0, started_ago=600)]
        reserve = Reserve(cpu=1.0, memory_mib=0, disk_mib=0)
        requested = {"cpu": 4.0, "memory_mib": 1024, "disk_mib": 1024}
        self.assertEqual(admission.admit(sample, quiet, reserve, NOW, requested, 0.0)["cpu"], 6.0)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, quiet, reserve, NOW, requested, FLOOR)
        self.assertEqual((caught.exception.details["kind"], caught.exception.details["resources"],
                          caught.exception.details["room"]["cpu"]), ("transient_shortage", ["cpu"], 2.2))

    def test_whose_usage_the_room_reads(self):
        cases = ((grant("g", state="running", started_ago=30), 0.0, True),
                 (grant("g", state="running", started_ago=120), 0.0, False),
                 (grant("g", state="running", started_ago=120), 0.5, True),
                 (grant("g", state="exited", started_ago=120), 0.5, False),
                 (grant("g", state="exited", started_ago=30), 0.5, True),
                 (grant("g", state="offered"), 0.5, True),
                 (grant("g", state="released", started_ago=120), 0.5, False),
                 (grant("g", state="released", started_ago=30), 0.0, False))
        for item, floor, counts in cases:
            with self.subTest(state=item["state"], started=item["started_at"], floor=floor):
                self.assertIs(admission.usage_counts(item, NOW, floor), counts)

    def test_grant_in_startup_window_owes_budget_minus_measured_usage(self):
        sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
        sample.own_usage = {"g1": {"cpu": 1.5, "memory_mib": 1000}}
        sample.workdir_mib = {"g1": 2048}
        room = admission.room(sample, [grant("g1", state="running", started_ago=30)], RESERVE, NOW, FLOOR)
        self.assertEqual(room, {"cpu": 8.5, "memory_mib": 24856, "disk_mib": 94880})

    def test_terminal_grants_do_not_count(self):
        sample = host_sample(cpu_total=16, cpu_busy=0, memory_available_mib=30000, disk_free_mib=100000)
        room = admission.room(sample, [grant("g1", state="released")], RESERVE, NOW, FLOOR)
        self.assertEqual(room, {"cpu": 14.0, "memory_mib": 25904, "disk_mib": 94880})


class AdmitTest(unittest.TestCase):
    def test_request_above_host_capacity_minus_reserve_is_a_static_refusal(self):
        sample = host_sample(cpu_total=8)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, [], RESERVE, NOW, {"cpu": 7.0, "memory_mib": 1024, "disk_mib": 1024}, FLOOR)
        error = caught.exception
        self.assertEqual(error.code, "insufficient_capacity")
        self.assertEqual(error.exit_code, 10)
        self.assertEqual(error.details["kind"], "exceeds_static_cap")
        self.assertFalse(error.details["retryable"])
        self.assertEqual(error.details["resources"], ["cpu"])
        self.assertEqual(error.details["requested"]["cpu"], 7.0)
        self.assertEqual(error.details["capacity"], {"cpu": 6.0, "memory_mib": 61440, "disk_mib": 494880})

    def test_request_equal_to_the_static_capacity_is_a_measurement_boundary_even_on_an_idle_host(self):
        sample = host_sample(cpu_total=16, cpu_busy=0, memory_total_mib=16384, memory_available_mib=16384)
        for requested, resources in (({"cpu": 14.0, "memory_mib": 1024, "disk_mib": 1024}, ["cpu"]),
                                     ({"cpu": 1.0, "memory_mib": 12288, "disk_mib": 1024}, ["memory_mib"])):
            with self.subTest(resources), self.assertRaises(ProgonError) as caught:
                admission.admit(sample, [], RESERVE, NOW, requested, FLOOR)
            self.assertEqual((caught.exception.details["kind"], caught.exception.details["resources"]),
                             ("measurement_boundary", resources))
            self.assertFalse(caught.exception.details["retryable"])

    def test_static_refusal_wins_over_a_shortage_of_another_resource(self):
        sample = host_sample(cpu_total=16, memory_available_mib=100)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, [], RESERVE, NOW, {"cpu": 15.0, "memory_mib": 1024, "disk_mib": 1024}, FLOOR)
        self.assertEqual((caught.exception.details["kind"], caught.exception.details["resources"]),
                         ("exceeds_static_cap", ["cpu"]))

    def test_shortage_lists_at_most_eight_holders(self):
        sample = host_sample(cpu_total=16)
        live = [grant("g%d" % n, cpu=1.0, number=n) for n in range(10)]
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, live, RESERVE, NOW, {"cpu": 5.0, "memory_mib": 1024, "disk_mib": 1024}, FLOOR)
        details = caught.exception.details
        self.assertEqual(details["kind"], "transient_shortage")
        self.assertTrue(details["retryable"])
        self.assertEqual(details["room"]["cpu"], 4.0)
        self.assertEqual(len(details["holders"]), 8)
        self.assertEqual(details["holders"][0], {"grant_id": "g0", "task": "task-0", "cpu": 1.0, "memory_mib": 2048})

    def test_request_that_fits_returns_the_room(self):
        sample = host_sample(cpu_total=16)
        room = admission.admit(sample, [], RESERVE, NOW, {"cpu": 13.5, "memory_mib": 1024, "disk_mib": 1024}, FLOOR)
        self.assertEqual(room["cpu"], 14.0)

    def test_too_few_free_inodes_refuses(self):
        sample = host_sample(inodes_free=10)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, [], RESERVE, NOW, {"cpu": 1.0, "memory_mib": 1024, "disk_mib": 1024}, FLOOR)
        self.assertEqual(caught.exception.details["resources"], ["inodes"])
        self.assertEqual(caught.exception.details["kind"], "transient_shortage")


if __name__ == "__main__":
    unittest.main()
