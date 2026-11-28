"""Release (protocol §3): broker cleanup, Docker objects by label, workdir removal, idempotency, diagnostics."""

import fcntl
import json
import os
import unittest

from pathlib import Path

from progon_server import preparation, store
from progon_server.broker.context import process_start_ticks
from progon_server.broker.errors import BrokerError
from tests.broker_fakes import FakeNative
from tests.support import Site, foreign_directory, make_tar


def write_job(root, job_id, gid, *, state, kind="pull", **fields):
    """A preparation job record as the preparation component stores it (protocol §5)."""
    directory = Path(root) / "state" / "preparations"
    directory.mkdir(parents=True, exist_ok=True)
    record = {"job_id": job_id, "grant_id": gid, "owner": "alice", "kind": kind, "state": state,
              "started_at": "2026-11-16T08:57:57+00:00", "finished_at": None, "pid": None,
              "pid_start_ticks": None, "error_code": None, "image_id": None, **fields}
    (directory / f"{job_id}.json").write_text(json.dumps(record))


def job(root, job_id):
    return json.loads((Path(root) / "state" / "preparations" / f"{job_id}.json").read_text())


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()
        self.gid = self.grant["grant_id"]
        self.cred = self.site.cred(self.grant)
        self.labels = {"progon.grant": self.gid, "progon.owner": "alice"}

    def test_release_removes_everything_the_grant_holds(self):
        self.site.ok(self.site.start(self.grant, network="grant", broker=True))
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "fixture", self.labels)
        self.site.docker.add_volume(prefix + "data", self.labels)
        leftover = store.uploads_dir(self.site.root, self.gid) / ".upload-0123456789ab"  # an interrupted upload
        leftover.mkdir(parents=True)
        (leftover / "half.txt").write_bytes(b"half")
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertFalse(store.uploads_dir(self.site.root, self.gid).exists())
        self.assertEqual(self.site.docker.containers, {})
        self.assertEqual(self.site.docker.networks, {})
        self.assertEqual(self.site.docker.volumes, {})
        self.assertFalse((self.site.root / "runs" / self.gid).exists())
        self.assertEqual(self.site.broker.cleaned, [self.gid])
        self.assertEqual(self.site.stored(self.grant)["state"], "released")

    def test_release_removes_images_built_by_the_grant_and_keeps_shared_ones(self):
        self.site.docker.images["built:1"] = {"Id": "sha256:" + "d" * 64,
                                              "Config": {"Env": [], "Labels": dict(self.labels)}}
        self.site.docker.images["foreign:1"] = {"Id": "sha256:" + "e" * 64,
                                                "Config": {"Env": [], "Labels": {"progon.grant": "f" * 32,
                                                                                 "progon.owner": "bob"}}}
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertNotIn("built:1", self.site.docker.images)
        self.assertIn("foreign:1", self.site.docker.images)
        self.assertIn("python:3.12.16-bookworm", self.site.docker.images)

    def test_release_removes_the_tags_of_the_grants_namespace_and_no_other(self):
        # A loaded image carries the labels its archive gave it: it is found by the grant's tags, removed by tag.
        own = "pg-" + self.gid[:12]
        self.site.docker.images[own + "/load:%s-0" % ("a" * 24)] = {"Id": "sha256:" + "d" * 64, "Config": {}}
        self.site.docker.images["pg-ffffffffffff/load:%s-0" % ("b" * 24)] = {"Id": "sha256:" + "d" * 64, "Config": {}}
        self.site.docker.images["own:1"] = {"Id": "sha256:" + "d" * 64, "Config": {}}
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual(sorted(tag for tag in self.site.docker.images if "d" * 64 in self.site.docker.images[tag]["Id"]),
                         ["own:1", "pg-ffffffffffff/load:%s-0" % ("b" * 24)])

    def test_release_is_idempotent(self):
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))

    def test_commands_after_release_are_refused(self):
        self.site.call("release", *self.cred)
        code, document, _ = self.site.start(self.grant)
        self.assertEqual((code, document["error"]["code"]), (4, "grant_released"))

    def test_read_only_directories_left_by_the_run_are_removed(self):
        self.site.ok(self.site.call("upload", *self.cred, stdin=make_tar([("pkg/file.txt", "file", b"x")])))
        package = self.site.root / "runs" / self.gid / "repo" / "pkg"
        os.chmod(package, 0o500)
        code, _, _ = self.site.call("release", *self.cred)
        self.assertEqual(code, 0)
        self.assertFalse((self.site.root / "runs" / self.gid).exists())

    def test_pending_image_preparation_of_the_grant_blocks_release(self):
        own = os.getpid()
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "fixture", self.labels)
        write_job(self.site.root, "a" * 24, self.gid, state="running", pid=own, pid_start_ticks=process_start_ticks(own),
                  reference="alpine:3.20")
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"]), (10, "preparation_pending"))
        self.assertEqual({key: document["error"]["details"][key] for key in ("job_id", "kind", "image", "grant_id", "state")},
                         {"job_id": "a" * 24, "kind": "pull", "image": "alpine:3.20", "grant_id": self.gid,
                          "state": "running"})
        self.assertEqual(len(self.site.docker.containers), 1)
        self.assertEqual(self.site.broker.cleaned, [])
        self.assertEqual(self.site.stored(self.grant)["state"], "offered")
        write_job(self.site.root, "a" * 24, "f" * 32, state="running", pid=own, pid_start_ticks=process_start_ticks(own))
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)

    def test_unknown_preparation_of_the_grant_blocks_release(self):
        write_job(self.site.root, "b" * 24, self.gid, state="unknown", pid=None)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"]), (10, "preparation_pending"))
        self.assertEqual(job(self.site.root, "b" * 24)["state"], "unknown")

    def test_release_recovers_an_abandoned_preparation_of_the_grant(self):
        write_job(self.site.root, "c" * 24, self.gid, state="running", pid=None)
        write_job(self.site.root, "d" * 24, self.gid, state="running", kind="build", holder="inprocess",
                  request_token="0" * 16, pid=None)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual((job(self.site.root, "c" * 24)["state"], job(self.site.root, "d" * 24)["state"]),
                         ("failed", "failed"))

    def test_release_is_not_held_up_by_an_image_preparation_of_another_grant(self):
        # The VM-wide preparation flock is held for a whole pull or build of another grant (up to 15 min).
        (self.site.root / "state").mkdir(exist_ok=True)
        fd = os.open(self.site.root / "state" / "preparation.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "fixture", self.labels)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document.get("state")), (0, "released"))
        self.assertEqual(self.site.docker.containers, {})
        self.assertEqual(self.site.stored(self.grant)["state"], "released")

    def test_the_grant_is_closed_to_image_preparation_before_the_broker_cleanup(self):
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "fixture", self.labels)
        refused = []
        broker_cleanup = self.site.broker.cleanup

        def cleanup_broker(root, grant):
            with self.assertRaises(BrokerError) as caught:
                preparation.pull(root, store.read_grant(root, self.gid), "alpine:3.20", native=FakeNative(),
                                 wait_seconds=0.3)
            refused.append(caught.exception.code)
            broker_cleanup(root, grant)

        self.site.broker.cleanup = cleanup_broker
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual(refused, ["grant_closed"])
        self.assertEqual(preparation.pending(self.site.root), [])

    def test_a_second_cleanup_of_the_grant_is_refused_while_the_first_runs(self):
        self.site.ok(self.site.start(self.grant))
        seen = []
        broker_cleanup = self.site.broker.cleanup

        def cleanup_broker(root, grant):
            seen.append(self.site.call("release", *self.cred)[1]["error"])
            seen.append(self.site.call("gc")[1]["pending"])
            broker_cleanup(root, grant)

        self.site.broker.cleanup = cleanup_broker
        self.assertEqual(self.site.call("release", *self.cred)[0], 0)
        self.assertEqual((seen[0]["code"], seen[0]["details"]["cause"]), ("cleanup_pending", "cleanup_running"))
        self.assertEqual(seen[1], [{"grant_id": self.gid, "code": "cleanup_pending"}])
        self.assertEqual(self.site.broker.cleaned, [self.gid])
        self.assertEqual(self.site.stored(self.grant)["state"], "released")

    def test_gc_finishes_a_release_refused_by_a_pending_preparation_of_the_grant(self):
        own = os.getpid()
        write_job(self.site.root, "f" * 24, self.gid, state="running", pid=own, pid_start_ticks=process_start_ticks(own))
        self.assertEqual(self.site.call("release", *self.cred)[1]["error"]["code"], "preparation_pending")
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("offered", True))
        write_job(self.site.root, "f" * 24, self.gid, state="succeeded", pid=own, pid_start_ticks=process_start_ticks(own))
        _, document, _ = self.site.call("gc")  # the deadline is far away: the release is finished, not expired
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        self.assertEqual(self.site.stored(self.grant)["state"], "released")

    def test_expiry_waits_for_a_pending_preparation_of_the_grant(self):
        own = os.getpid()
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "fixture", self.labels)
        write_job(self.site.root, "e" * 24, self.gid, state="running", pid=own, pid_start_ticks=process_start_ticks(own))
        self.site.clock.advance(901)
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["pending"], [{"grant_id": self.gid, "code": "cleanup_pending"}])
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("expired", True))
        self.assertEqual(len(self.site.docker.containers), 1)
        self.assertEqual(self.site.broker.cleaned, [])
        write_job(self.site.root, "e" * 24, self.gid, state="succeeded", pid=own, pid_start_ticks=process_start_ticks(own))
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        self.assertEqual(self.site.docker.containers, {})

    def test_object_with_a_foreign_owner_keeps_the_cleanup_pending(self):
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "intruder", {"progon.grant": self.gid, "progon.owner": "mallory"})
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        self.assertEqual(len(self.site.docker.containers), 1)
        self.assertTrue(self.site.stored(self.grant)["cleanup_pending"])
        self.site.docker.containers.clear()
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["state"]), (0, "released"))

    def test_gc_finishes_a_release_that_could_not_finish_without_waiting_for_the_deadline(self):
        prefix = store.name_prefix(self.gid)
        self.site.docker.add_container(prefix + "intruder", {"progon.grant": self.gid, "progon.owner": "mallory"})
        self.assertEqual(self.site.call("release", *self.cred)[1]["error"]["code"], "cleanup_pending")
        self.assertEqual(self.site.stored(self.grant)["state"], "offered")  # not terminal, the deadline is far away
        self.site.docker.containers.clear()
        _, document, _ = self.site.call("gc")
        self.assertEqual(document["removed"], [{"grant_id": self.gid, "action": "cleaned"}])
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("released", False))

    def test_workdir_with_a_foreign_marker_is_not_removed(self):
        marker = self.site.root / "runs" / self.gid / ".owner"
        marker.write_text('{"grant_id": "%s", "owner": "mallory"}' % self.gid)
        code, document, _ = self.site.call("release", *self.cred)
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        self.assertEqual(document["error"]["details"]["cause"], "ownership_mismatch")
        self.assertTrue(marker.exists())


class ReclaimImageTest(unittest.TestCase):
    """A directory of another uid is given back by the reclaim helper; its image may have been removed (protocol §3)."""

    def setUp(self):
        self.site = Site(self)
        self.grant = self.site.grant()
        self.cred = self.site.cred(self.grant)
        self.workdir = self.site.root / "runs" / self.grant["grant_id"]
        self.site.ok(self.site.call("upload", *self.cred, stdin=make_tar([("cache/file.txt", "file", b"x")])))
        self.reclaim = self.site.docker.images.pop("reclaim:1")  # removed from the host by someone else

    def release(self):
        with foreign_directory(self.site.docker, self.workdir / "repo" / "cache"):
            return self.site.call("release", *self.cred)

    def test_a_missing_reclaim_image_is_pulled_and_the_release_finishes(self):
        self.site.docker.registry["reclaim:1"] = self.reclaim
        code, document, _ = self.release()
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertEqual(self.site.docker.pulls, [("reclaim:1", "linux/amd64")])
        self.assertEqual(len(self.site.docker.reclaims), 1)
        self.assertIn(self.reclaim["Id"], self.site.docker.created[-1])
        self.assertFalse(self.workdir.exists())
        stored = self.site.stored(self.grant)
        self.assertEqual((stored["state"], stored["cleanup_pending"]), ("released", False))

    def test_a_failed_pull_keeps_the_cleanup_pending_with_the_reason(self):
        self.site.docker.pull_stderr = "Error response from daemon: pull access denied for reclaim"
        code, document, _ = self.release()
        self.assertEqual((code, document["error"]["code"]), (10, "cleanup_pending"))
        details = document["error"]["details"]
        self.assertEqual((details["cause"], details["image"], details["reason"]),
                         ("reclaim_failed", "reclaim:1", "registry_auth_denied"))
        self.assertEqual(self.site.docker.reclaims, [])
        self.assertTrue(self.workdir.exists())
        self.assertTrue(self.site.stored(self.grant)["cleanup_pending"])
        # The next release pulls again once the registry answers.
        self.site.docker.pull_stderr = None
        self.site.docker.registry["reclaim:1"] = self.reclaim
        code, document, _ = self.release()
        self.assertEqual((code, document["state"]), (0, "released"))
        self.assertFalse(self.workdir.exists())


class DiagnosticsTest(unittest.TestCase):
    def test_refusals_are_grouped_and_visible_after_release(self):
        site = Site(self)
        grant = site.grant()
        cred = site.cred(grant)
        site.start(grant, unknown=1)
        site.start(grant, unknown=2)
        site.call("release", *cred)
        code, document, _ = site.call("diagnostics", *cred)
        self.assertEqual(code, 0)
        self.assertEqual(document["state"], "released")
        groups = {g["error_code"]: g for g in document["refusal_digest"]["groups"]}
        self.assertEqual(groups["invalid_spec"]["count"], 2)
        self.assertFalse(document["refusal_digest"]["dropped"])
        self.assertLessEqual(len(document["events"]), 128)
        kinds = [event["kind"] for event in document["events"]]
        self.assertIn("released", kinds)

    def test_events_appended_by_another_component_appear(self):
        site = Site(self)
        grant = site.grant()
        store.append_event(site.root, grant["grant_id"], {"at": store.iso(site.clock()), "kind": "broker_refusal",
                                                          "code": "create_denied", "http_status": 403,
                                                          "message": "privileged"})
        _, document, _ = site.call("diagnostics", *site.cred(grant))
        groups = document["refusal_digest"]["groups"]
        self.assertIn({"error_code": "create_denied", "http_status": 403, "count": 1,
                       "last_event_time": store.iso(site.clock())}, groups)


    def test_diagnostics_is_read_only_secret_free_and_groups_only_refusals(self):
        # The view matches the export, writes nothing and holds no secrets.
        site = Site(self)
        grant = site.grant()
        gid = grant["grant_id"]
        site.start(grant, unknown=1)
        store.append_event(site.root, gid, {"at": store.iso(site.clock()), "kind": "broker_refusal",
                                            "code": "docker_api_error", "http_status": 409, "message": "conflict"})
        path = store.grant_path(site.root, gid)
        before = path.read_bytes()
        code, document, raw = site.call("diagnostics", *site.cred(grant))
        self.assertEqual(code, 0)
        self.assertEqual(path.read_bytes(), before)
        for secret in (grant["token"], json.loads(before)["token_hash"]):
            self.assertNotIn(secret.encode(), raw)
        groups = {(g["error_code"], g["http_status"]): g["count"] for g in document["refusal_digest"]["groups"]}
        self.assertEqual(groups, {("invalid_spec", None): 1, ("docker_api_error", 409): 1})
        self.assertEqual((document["oom_killed_total"], document["last_oom_container"]), (0, None))

    def test_container_states_are_live_during_the_run_and_recorded_after_release(self):
        site = Site(self)
        grant = site.grant(cpu="4", memory="4096")
        gid = grant["grant_id"]
        cred = site.cred(grant)
        runner = site.ok(site.start(grant, cpu=1, memory_mib=1024))["container_id"]
        fixture = site.docker.add_container(store.name_prefix(gid) + "pg", {"progon.grant": gid,
                                                                            "progon.owner": "alice"})
        site.docker.containers[fixture]["Config"]["Image"] = "postgres:17"
        site.docker.finish(fixture, 137, oom_killed=True)
        _, document, _ = site.call("diagnostics", *cred)
        states = {c["name"]: c for c in document["containers"]}
        self.assertEqual(states["pg"], {"container_id": fixture[:12], "name": "pg", "image": "postgres:17",
                                        "state": "exited", "exit_code": 137, "oom_killed": True,
                                        "recorded_at": store.iso(site.clock()), "removed": False})
        runner_name = next(name for name, c in states.items() if c["container_id"] == runner[:12])
        self.assertEqual((states[runner_name]["state"], states[runner_name]["exit_code"]), ("running", None))
        site.docker.finish(runner, 3)
        site.ok(site.call("release", *cred))
        self.assertEqual(site.docker.list_containers("progon.grant=" + gid), [])
        _, document, _ = site.call("diagnostics", *cred)
        states = {c["name"]: c for c in document["containers"]}
        self.assertEqual({name: (c["state"], c["exit_code"], c["oom_killed"], c["removed"]) for name, c in states.items()},
                         {"pg": ("exited", 137, True, True), runner_name: ("exited", 3, False, True)})
        self.assertFalse(document["containers_dropped"])

    def test_oom_counters_count_each_oom_killed_container_once_and_never_go_down(self):
        site = Site(self)
        grant = site.grant(cpu="4", memory="4096")
        gid = grant["grant_id"]
        cred = site.cred(grant)
        site.ok(site.start(grant, cpu=1, memory_mib=1024))
        labels = {"progon.grant": gid, "progon.owner": "alice"}

        def counters():
            _, document, _ = site.call("diagnostics", *cred)
            return document["oom_killed_total"], document["last_oom_container"]

        self.assertEqual(counters(), (0, None))
        pg = site.docker.add_container(store.name_prefix(gid) + "pg", labels)
        site.docker.finish(pg, 137, oom_killed=True)
        self.assertEqual(counters(), (1, "pg"))
        self.assertEqual(counters(), (1, "pg"))  # seen again: the same container
        site.docker.containers.pop(pg)  # removed by the daemon (`--rm`) without any record of the server
        self.assertEqual(counters(), (1, "pg"))
        redis = site.docker.add_container(store.name_prefix(gid) + "redis", labels)
        site.docker.finish(redis, 137, oom_killed=True)
        site.ok(site.call("wait", *cred, "--seconds", "0"))  # a command that reconciles records it
        self.assertEqual(counters(), (2, "redis"))
        for number in range(store.MAX_CONTAINER_STATES + 2):  # the records of both are dropped
            store.append_container_state(site.root, gid, {"Id": "%012x" % (number + 1) + "0" * 52, "Name": "/other-%d" % number,
                                                          "State": {"Status": "exited", "ExitCode": 0}})
        _, document, _ = site.call("diagnostics", *cred)
        self.assertTrue(document["containers_dropped"])
        self.assertEqual((document["oom_killed_total"], document["last_oom_container"]), (2, "redis"))
        site.ok(site.call("release", *cred))
        self.assertEqual(counters(), (2, "redis"))

    def test_event_log_keeps_the_newest_128_and_reports_the_loss(self):
        site = Site(self)
        grant = site.grant()
        for number in range(130):
            store.append_event(site.root, grant["grant_id"], {"at": store.iso(site.clock()), "kind": "probe-%d" % number})
        _, document, _ = site.call("diagnostics", *site.cred(grant))
        self.assertEqual(len(document["events"]), 128)
        self.assertEqual(document["events"][-1]["kind"], "probe-129")
        self.assertTrue(document["refusal_digest"]["dropped"])


if __name__ == "__main__":
    unittest.main()
