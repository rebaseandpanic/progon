"""Admission (protocol §4): room = measured free - reserve - startup debt; disk also minus unused budgets."""

import unittest

from progon_server import admission, store
from progon_server.config import Reserve
from progon_server.errors import ProgonError
from tests.support import host_sample

NOW = 1_800_000_000.0
RESERVE = Reserve(cpu=2.0, memory_mib=4096, disk_mib=5120)


def grant(gid, state="offered", cpu=4.0, memory_mib=2048, disk_mib=2048, started_ago=None, number=0):
    return {"grant_id": gid, "state": state, "cpu": cpu, "memory_mib": memory_mib, "disk_mib": disk_mib,
            "task": "task-%d" % number, "created_at": store.iso(NOW - 1000 + number),
            "started_at": store.iso(NOW - started_ago) if started_ago is not None else None,
            "workdir": "/nonexistent"}


class RoomTest(unittest.TestCase):
    def test_unstarted_grant_counts_its_full_budget_as_debt(self):
        sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
        sample.workdir_mib = {"g1": 548}
        room = admission.room(sample, [grant("g1")], RESERVE, NOW)
        self.assertEqual(room, {"cpu": 7.0, "memory_mib": 23856, "disk_mib": 93380})

    def test_grant_started_over_a_minute_ago_has_no_debt(self):
        sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
        sample.workdir_mib = {"g1": 2048}
        room = admission.room(sample, [grant("g1", state="running", started_ago=120)], RESERVE, NOW)
        self.assertEqual(room, {"cpu": 11.0, "memory_mib": 25904, "disk_mib": 94880})

    def test_grant_in_startup_window_owes_budget_minus_measured_usage(self):
        sample = host_sample(cpu_total=16, cpu_busy=3, memory_available_mib=30000, disk_free_mib=100000)
        sample.own_usage = {"g1": {"cpu": 1.5, "memory_mib": 1000}}
        sample.workdir_mib = {"g1": 2048}
        room = admission.room(sample, [grant("g1", state="running", started_ago=30)], RESERVE, NOW)
        self.assertEqual(room, {"cpu": 8.5, "memory_mib": 24856, "disk_mib": 94880})

    def test_terminal_grants_do_not_count(self):
        sample = host_sample(cpu_total=16, cpu_busy=0, memory_available_mib=30000, disk_free_mib=100000)
        room = admission.room(sample, [grant("g1", state="released")], RESERVE, NOW)
        self.assertEqual(room, {"cpu": 14.0, "memory_mib": 25904, "disk_mib": 94880})


class AdmitTest(unittest.TestCase):
    def test_request_above_host_capacity_minus_reserve_is_a_static_refusal(self):
        sample = host_sample(cpu_total=8)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, [], RESERVE, NOW, {"cpu": 7.0, "memory_mib": 1024, "disk_mib": 1024})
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
                admission.admit(sample, [], RESERVE, NOW, requested)
            self.assertEqual((caught.exception.details["kind"], caught.exception.details["resources"]),
                             ("measurement_boundary", resources))
            self.assertFalse(caught.exception.details["retryable"])

    def test_static_refusal_wins_over_a_shortage_of_another_resource(self):
        sample = host_sample(cpu_total=16, memory_available_mib=100)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, [], RESERVE, NOW, {"cpu": 15.0, "memory_mib": 1024, "disk_mib": 1024})
        self.assertEqual((caught.exception.details["kind"], caught.exception.details["resources"]),
                         ("exceeds_static_cap", ["cpu"]))

    def test_shortage_lists_at_most_eight_holders(self):
        sample = host_sample(cpu_total=16)
        live = [grant("g%d" % n, cpu=1.0, number=n) for n in range(10)]
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, live, RESERVE, NOW, {"cpu": 5.0, "memory_mib": 1024, "disk_mib": 1024})
        details = caught.exception.details
        self.assertEqual(details["kind"], "transient_shortage")
        self.assertTrue(details["retryable"])
        self.assertEqual(details["room"]["cpu"], 4.0)
        self.assertEqual(len(details["holders"]), 8)
        self.assertEqual(details["holders"][0], {"grant_id": "g0", "task": "task-0", "cpu": 1.0, "memory_mib": 2048})

    def test_request_that_fits_returns_the_room(self):
        sample = host_sample(cpu_total=16)
        room = admission.admit(sample, [], RESERVE, NOW, {"cpu": 13.5, "memory_mib": 1024, "disk_mib": 1024})
        self.assertEqual(room["cpu"], 14.0)

    def test_too_few_free_inodes_refuses(self):
        sample = host_sample(inodes_free=10)
        with self.assertRaises(ProgonError) as caught:
            admission.admit(sample, [], RESERVE, NOW, {"cpu": 1.0, "memory_mib": 1024, "disk_mib": 1024})
        self.assertEqual(caught.exception.details["resources"], ["inodes"])
        self.assertEqual(caught.exception.details["kind"], "transient_shortage")


if __name__ == "__main__":
    unittest.main()
