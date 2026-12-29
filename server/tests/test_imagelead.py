"""Who builds a key (protocol §3 `image-build`, "One build of a key"): one build of a key at a time on a daemon, from
any root; the waiters get its image or its failure; the lead passes to a waiter when the builder leaves; the stops of
a stage (cancel, a closed grant, a lost session, its time limit) in each operation that blocks.

Two roots share one image store and one daemon (the Docker double), with real flocks in temporary directories; the
real builder runs with `docker exec buildctl` replaced (tests.test_imagebuilder), each executor in a thread of its
own; the clock is the test's: only the test moves it, and the executors' sleeps are short real ones."""

import base64
import contextlib
import json
import os
import threading
import time
import types
from unittest import mock

from progon_server import config, imagebuilder, imagedisk, imagestage, imagestore, preparation, store
from progon_server.errors import ProgonError
from tests.support import Site
from tests.test_imagebuilder import SUCCESS, Builder
from tests.test_imagestage import ALPINE, CHAIN

STOPS_WITHIN = 2  # seconds of real time from a stop to the end of the stage
WAITER_HANG_GUARD = 60  # fail a stuck stage in the waiter scenario


def app(n):
    """A folder `app` of its own key."""
    return {"app": "FROM %s\nRUN echo %d\n" % (ALPINE, n)}


class LeadCase(Builder):
    def setUp(self):
        super().setUp()
        toml = "image_store = %s\n%s" % (json.dumps(str(self.site.image_store)), self.toml)
        self.other = Site(self, toml=toml)  # a second root of the same daemon and image store
        self.other.docker, self.other.preparation = self.site.docker, self.site.preparation
        self.other.clock = self.other.elapsed = self.site.clock
        self.other.context = self.site.context
        self.every = {}
        self.gate = threading.Event()  # buildctl of a gated folder runs until it is set
        self.gated = {"app"}
        self.building = []  # per attempt that reached buildctl: (its labels, the other containers of its key then)
        self.during = self.hold

    def sleep(self, seconds):
        time.sleep(0.002)  # the executors poll: they let the others run, the clock stays the test's

    def hold(self, attempt, stopped):
        info = self.site.docker.inspect_container(attempt["cid"])
        labels = info["Config"]["Labels"]
        others = [cid for cid in self.site.docker.list_containers(
            "%s=%s" % (imagebuilder.LABEL_KEYHASH, labels[imagebuilder.LABEL_KEYHASH])) if cid != attempt["cid"]]
        self.building.append((labels, others, self.store().read_attempt(attempt["key"])))
        while attempt["folder"] in self.gated and not self.gate.is_set():
            if stopped():
                return None
            time.sleep(0.002)
        return None

    def begin(self, grant, folders, final, timeout=600, send=True):
        answer = super().begin(grant, folders, final, timeout=timeout, send=send)
        # the folders sent are fresh on the test's clock, which gc compares them with (a later acquire runs gc)
        moment = self.site.clock()
        for meta in (self.site.image_store / "contexts" / "meta").glob("*.json"):
            os.utime(meta, (moment, moment))
        self.every.update(self.sent)
        self.sent = dict(self.every)  # buildctl finds the folder of an attempt among every folder sent
        return answer

    def on(self, site):
        """Commands of the test go to `site` inside the block."""
        case = self

        class Swap:
            def __enter__(self):
                self.saved, case.site = case.site, site

            def __exit__(self, *_):
                case.site = self.saved
        return Swap()

    def stage(self, site, folders, final="app", timeout=600, project="demo"):
        with self.on(site):
            grant = self.grant(project)
            self.begin(grant, folders, final, timeout=timeout)
        return grant

    def start(self, grant, site=None):
        site = site or self.site
        ctx = site.context(site.root, config.load(site.root))
        thread = threading.Thread(target=imagestage.execute, args=(ctx, grant["grant_id"]), daemon=True)
        thread.start()
        self.addCleanup(self.finish, thread)
        return thread

    def finish(self, thread):
        self.gate.set()
        thread.join(10)

    def until(self, predicate, what="the condition"):
        deadline = time.monotonic() + 10
        while not predicate():
            if time.monotonic() > deadline:
                self.fail("not reached: %s" % what)
            time.sleep(0.002)

    def mode(self, grant, site=None):
        return imagestage.read_record((site or self.site).root, grant["grant_id"])["current"]["mode"]

    def waiting(self, grant, site=None):
        self.until(lambda: self.mode(grant, site) == "waiting", "the stage waits")

    def outcome(self, grant, site=None):
        with self.on(site or self.site):
            return self.poll(grant)["outcome"]

    def beat(self, *pairs):
        """A heartbeat (`--poll`) of each (grant, site)."""
        for grant, site in pairs:
            with self.on(site):
                self.poll(grant)

    def cancel(self, grant, site=None):
        with self.on(site or self.site):
            return self.ok(grant, "--cancel")

    def stops(self, thread):
        thread.join(STOPS_WITHIN)
        self.assertFalse(thread.is_alive(), "the stage did not stop within %d s" % STOPS_WITHIN)

    def key_of(self, folders):
        """The key of a folder: a stage of it begun and cancelled at buildctl, which leaves nothing of the key."""
        grant = self.stage(self.site, folders)
        thread = self.start(grant)
        count = len(self.building)
        self.until(lambda: len(self.building) > count, "buildctl runs")
        self.cancel(grant)
        self.stops(thread)
        return self.building[-1][0][imagebuilder.LABEL_KEYHASH], self.attempts[-1]["key"]


class OneBuildTest(LeadCase):
    def test_three_stages_of_a_key_on_two_roots_make_one_attempt_and_share_its_image(self):
        self.image(ALPINE)
        stages = [(self.stage(self.site, app(1)), self.site), (self.stage(self.other, app(1), project="p2"), self.other),
                  (self.stage(self.site, app(1), project="p3"), self.site)]
        lead = self.start(*stages[0])
        self.until(lambda: self.building, "buildctl runs")
        waiters = [self.start(*stage) for stage in stages[1:]]
        for stage in stages[1:]:
            self.waiting(*stage)
        with self.on(self.other):
            self.assertEqual(self.poll(stages[1][0])["current"]["mode"], "waiting")
        self.site.clock.advance(30)
        self.beat(*stages)
        self.gate.set()
        for thread in [lead, *waiters]:
            thread.join(10)
        outcomes = [self.outcome(*stage) for stage in stages]
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(len({outcome["image_id"] for outcome in outcomes}), 1, outcomes)
        self.assertEqual([outcome["images"][0]["result"] for outcome in outcomes], ["built", "waited", "waited"])
        key = self.attempts[0]["key"]
        record = self.store().read_record(key)
        self.assertEqual(record["used_at"], store.iso(self.site.clock()))
        self.assertEqual(record["projects"], [["demo", "app"], ["p2", "app"], ["p3", "app"]])  # each wait a use
        self.assertTrue((self.site.image_store / "keys" / (key + ".lock")).exists())
        for root in (self.site.root, self.other.root):
            self.assertEqual(list(root.rglob(key + ".lock")), [])  # the lock of a key is the daemon's, not a root's

    def test_a_stage_of_another_key_a_ready_key_and_a_preparation_do_not_wait_for_a_build(self):
        self.image(ALPINE)
        self.gated = set()
        ready = self.stage(self.site, {"lib": "FROM %s\nRUN echo ready\n" % ALPINE}, "lib")
        self.execute(ready)
        self.gated = {"app"}
        count = len(self.building)
        lead_grant = self.stage(self.site, app(2))
        lead = self.start(lead_grant)
        self.until(lambda: len(self.building) > count, "buildctl runs")
        another = self.stage(self.other, {"tool": "FROM %s\nRUN echo another\n" % ALPINE}, "tool")
        with self.on(self.other):
            self.execute(another)  # in this thread: it returns while the build of the first key goes on
        present = self.stage(self.other, {"lib": "FROM %s\nRUN echo ready\n" % ALPINE}, "lib")
        with self.on(self.other):
            self.execute(present)
        with imagestore.attempt(preparation.lock_path(self.site.root), shared=False) as held:
            self.assertTrue(held)  # no build holds the preparation flock of a root
        self.assertTrue(lead.is_alive(), imagestage.read_record(self.site.root, lead_grant["grant_id"]))
        self.assertEqual(self.outcome(another, self.other)["images"][0]["result"], "built")
        self.assertEqual(self.outcome(present, self.other)["images"][0]["result"], "present")


class SharedFailureTest(LeadCase):
    def test_a_waiter_gets_the_leads_disk_preflight_refusal_without_rebuilding(self):
        folders = {"app": "FROM scratch\nRUN first\n"}
        first = self.stage(self.site, folders)
        second = self.stage(self.other, folders)
        entering, refuse = threading.Event(), threading.Event()
        self.addCleanup(refuse.set)
        self.gate.set()
        require = imagedisk.Room.require
        measurement = {"fs": "docker", "available_bytes": 64, "required_bytes": 128, "evictable_bytes": 0}

        def preflight(room, fs, path, *args, **kwargs):
            if room.gid == first["grant_id"] and fs == "docker":
                entering.set()
                if not refuse.wait(10):
                    raise AssertionError("waiter did not arrive at the build lock")
                raise ProgonError("image_insufficient_disk", "disk preflight refused", measurement)
            return require(room, fs, path, *args, **kwargs)

        with mock.patch.object(imagedisk.Room, "require", preflight):
            lead = self.start(first)
            self.until(entering.is_set, "the lead reached preflight")
            waiter = self.start(second, self.other)
            try:
                self.waiting(second, self.other)
            finally:
                refuse.set()
            self.stops(lead)
            self.stops(waiter)
        for grant, site in ((first, self.site), (second, self.other)):
            error = self.outcome(grant, site)["error"]
            self.assertEqual(error["code"], "image_insufficient_disk")
            self.assertEqual({name: error["details"][name] for name in measurement}, measurement)
        self.assertEqual(self.attempts, [])

    def test_the_waiters_of_a_failed_build_end_with_its_error_and_its_log_and_the_next_stage_builds_again(self):
        self.image(ALPINE)
        self.exit_codes["app"] = 1
        stages = [(self.stage(self.site, app(3)), self.site), (self.stage(self.other, app(3)), self.other),
                  (self.stage(self.site, app(3)), self.site)]
        lead = self.start(*stages[0])
        self.until(lambda: self.building, "buildctl runs")
        waiters = [self.start(*stage) for stage in stages[1:]]
        for stage in stages[1:]:
            self.waiting(*stage)
        self.gate.set()
        for thread in [lead, *waiters]:
            thread.join(10)
        errors = [self.outcome(*stage)["error"] for stage in stages]
        self.assertEqual(len(self.attempts), 1)  # no waiter built it again
        self.assertEqual({(error["code"], error["message"]) for error in errors},
                         {(errors[0]["code"], errors[0]["message"])})
        self.assertEqual(errors[0]["code"], "image_build_failed")
        key = self.attempts[0]["key"]
        attempt = self.building[0][0][imagebuilder.LABEL_ATTEMPT]
        shared, _ = imagestage.attempt_log(self.store(), key, attempt).read_view(0, imagestage.LOG_LIMIT)
        self.assertTrue(shared)
        for grant, site in stages[1:]:
            with self.on(site):
                log = self.ok(grant, "--log", "--folder", "app", "--offset", "0", "--max-bytes", str(1 << 20))
            self.assertIn(shared, base64.b64decode(log["data_b64"]))
        self.assertIsNone(self.store().read_record(key))
        self.exit_codes["app"] = 0
        again = self.stage(self.site, app(3))
        self.gate.set()
        self.execute(again)
        self.assertEqual(len(self.attempts), 2)  # a failure is not remembered
        self.assertEqual(self.outcome(again)["images"][0]["result"], "built")


class HandOverTest(LeadCase):
    def test_a_waiter_builds_the_key_once_the_builder_left_and_the_earlier_attempt_is_gone(self):
        self.image(ALPINE)
        leaving = {
            "cancelled": lambda lead, waiter: self.cancel(lead),
            "grant_closed": lambda lead, waiter: store.close_grant(self.site.root, lead["grant_id"]),
            "session_lost": lambda lead, waiter: (self.site.clock.advance(40), self.beat((waiter, self.other)),
                                                  self.site.clock.advance(21)),
            "timeout": lambda lead, waiter: (self.site.clock.advance(40), self.beat((lead, self.site), (waiter, self.other)),
                                             self.site.clock.advance(20)),
        }
        for n, (reason, leave) in enumerate(leaving.items(), 10):
            with self.subTest(reason):
                self.gate.clear()
                before = len(self.building)
                lead = self.stage(self.site, app(n), timeout=60 if reason == "timeout" else 600)
                waiter = self.stage(self.other, app(n))
                lead_thread = self.start(lead)
                self.until(lambda: len(self.building) > before, "buildctl runs")
                waiter_thread = self.start(waiter, self.other)
                self.waiting(waiter, self.other)
                leave(lead, waiter)
                self.stops(lead_thread)
                self.until(lambda: len(self.building) > before + 1, "the waiter's attempt runs")
                labels, others, current = self.building[-1]
                self.assertEqual(others, [])  # the earlier attempt's container is gone before the new one runs
                self.assertEqual(current, labels[imagebuilder.LABEL_ATTEMPT])
                self.gate.set()
                waiter_thread.join(10)
                error = imagestage.read_record(self.site.root, lead["grant_id"])["outcome"]["error"]
                self.assertEqual(error["code"], imagestage.STOP_CODES[reason])
                outcome = self.outcome(waiter, self.other)
                self.assertEqual(outcome["images"][0]["result"], "built", outcome)

    def test_an_attempt_whose_executor_died_is_removed_before_the_next_and_its_late_output_is_not_published(self):
        self.image(ALPINE)
        keyhash, key = self.key_of(app(20))
        dead = "0" * 16
        cid = self.site.docker.add_container("pg-000000000000-imgbuild", {
            imagebuilder.LABEL_KEYHASH: keyhash, imagebuilder.LABEL_ATTEMPT: dead})
        self.store().write_attempt(key, dead)
        grant = self.stage(self.site, app(20))
        self.gate.set()
        self.execute(grant)
        labels, others, current = self.building[-1]
        self.assertEqual(others, [])
        self.assertNotIn(cid, self.site.docker.containers)
        self.assertEqual(current, labels[imagebuilder.LABEL_ATTEMPT])
        self.assertEqual(self.outcome(grant)["images"][0]["result"], "built")
        late = types.SimpleNamespace(store=self.store(), key=key, folder="app")
        with self.assertRaises(ProgonError) as raised:
            imagebuilder._check_attempt(late, dead)
        self.assertEqual(raised.exception.details["reason"], "attempt_replaced")


class StopTest(LeadCase):
    def test_a_cancel_or_a_closed_grant_stops_a_build_without_waiters_within_two_seconds(self):
        self.image(ALPINE)

        def closing(grant):
            with store.grant_lock(self.site.root, grant["grant_id"]):
                stored = store.read_grant(self.site.root, grant["grant_id"])
                stored["closing"] = True
                store.write_grant(self.site.root, stored)
        for n, (reason, stop) in enumerate((("cancelled", self.cancel), ("grant_closed", closing)), 30):
            with self.subTest(reason):
                before = len(self.building)
                grant = self.stage(self.site, app(n))
                thread = self.start(grant)
                self.until(lambda: len(self.building) > before, "buildctl runs")
                stop(grant)
                self.stops(thread)
                error = imagestage.read_record(self.site.root, grant["grant_id"])["outcome"]["error"]
                self.assertEqual((error["code"], error["details"]["reason"]), ("image_grant_closed", reason))
                self.assertIsNone(self.store().read_record(self.attempts[-1]["key"]))
                self.assertNotIn(imagestore.image_reference(self.attempts[-1]["key"]), self.site.docker.images)

    def test_a_session_lives_59_seconds_after_its_last_heartbeat_and_not_60(self):
        self.image(ALPINE)
        grant = self.stage(self.site, app(40))
        thread = self.start(grant)
        self.until(lambda: self.building, "buildctl runs")
        heartbeat = imagestage.read_record(self.site.root, grant["grant_id"])["heartbeat"]
        self.site.clock.advance(heartbeat + 59 - self.site.clock())
        time.sleep(0.2)
        self.assertTrue(thread.is_alive())
        self.assertEqual(imagestage.read_record(self.site.root, grant["grant_id"])["state"], "running")
        self.site.clock.advance(1)
        self.stops(thread)
        record = imagestage.read_record(self.site.root, grant["grant_id"])
        self.assertEqual(record["outcome"]["error"]["details"]["reason"], "session_lost")
        self.assertIsNone(self.store().read_record(self.attempts[-1]["key"]))
        self.assertEqual(self.site.stored(grant)["state"], "offered")  # the grant lives on by its activation

    def test_a_cancel_stops_each_operation_that_blocks_within_two_seconds(self):
        reached = threading.Event()

        def blocking(stop):
            reached.set()
            while not stop():
                time.sleep(0.002)
            raise imagestore.Stopped(stop())

        def registry(_original):
            return lambda reference, stop=imagestore.never: blocking(stop)

        def pull(_original):
            return lambda reference, stop=imagestore.never: blocking(stop)

        def export(_original):
            return lambda reference, target, stop=imagestore.never: blocking(stop)

        def load(_original):
            return lambda archive, stop=imagestore.never: blocking(stop)
        places = {"resolving a base": (self.registry, "inspect", registry),
                  "pulling a base": (self.daemon, "pull", pull),
                  "exporting a neighbour": (self.daemon, "export", export),
                  "loading the built image": (self.daemon, "load", load)}
        self.gated = set()
        for n, (place, (double, name, make)) in enumerate(places.items(), 50):
            with self.subTest(place):
                base = "docker.io/library/alpine:3.%d" % n  # never resolved before: the registry is asked
                self.image(base)
                folders = ({"base": "FROM %s\nRUN echo %d\n" % (base, n), "app": "FROM progon.local/base\nRUN make\n"}
                           if place == "exporting a neighbour" else {"app": "FROM %s\nRUN echo %d\n" % (base, n)})
                if place == "exporting a neighbour":
                    self.execute(self.stage(self.site, {"base": folders["base"]}, "base"))  # base ready, not exported
                reached.clear()
                original = getattr(double, name)
                setattr(double, name, make(original))
                try:
                    grant = self.stage(self.site, folders)
                    thread = self.start(grant)
                    self.until(reached.is_set, place)
                    self.cancel(grant)
                    self.stops(thread)
                finally:
                    setattr(double, name, original)
                error = imagestage.read_record(self.site.root, grant["grant_id"])["outcome"]["error"]
                self.assertEqual(error["details"]["reason"], "cancelled")

    def test_a_cancel_stops_the_wait_for_a_keys_lock_and_a_hung_buildctl_within_two_seconds(self):
        self.image(ALPINE)
        _, key = self.key_of(app(60))
        with self.store().key_lock(key):
            grant = self.stage(self.site, app(60))
            thread = self.start(grant)
            self.waiting(grant)
            self.cancel(grant)
            self.stops(thread)
        grant = self.stage(self.site, app(60))
        thread = self.start(grant)
        count = len(self.building)
        self.until(lambda: len(self.building) > count, "buildctl runs")
        self.cancel(grant)  # buildctl answers nothing: its process is killed
        self.stops(thread)
        self.assertEqual(self.outcome(grant)["error"]["details"]["reason"], "cancelled")


class WaiterTest(LeadCase):
    def join_stage(self, thread, stage):
        thread.join(WAITER_HANG_GUARD)
        self.assertFalse(thread.is_alive(), "%s stage did not finish before the fixture hang guard" % stage)

    def test_a_waiter_observes_the_next_failure_after_a_successful_or_cancelled_attempt(self):
        self.image(ALPINE)
        for number, ending in enumerate(("succeeded", "cancelled"), 75):
            with self.subTest(ending=ending), contextlib.ExitStack() as cleanup:
                aborted = threading.Event()
                sleep = self.sleep
                workers = []

                def interruptible_sleep(seconds):
                    if aborted.is_set():
                        raise imagestore.Stopped("cancelled")
                    sleep(seconds)

                def start(grant, site=None):
                    thread = self.start(grant, site)
                    workers.append(thread)
                    return thread

                def release_workers():
                    aborted.set()
                    self.gate.set()
                    for thread in workers:
                        if thread.is_alive():
                            self.finish(thread)

                cleanup.enter_context(mock.patch.object(self, "sleep", interruptible_sleep))
                cleanup.callback(release_workers)
                folders = app(number)
                self.gate.clear()
                self.exit_codes["app"] = 0
                earlier = self.stage(self.site, folders)
                before = len(self.building)
                earlier_thread = start(earlier)
                self.until(lambda: len(self.building) > before, "the earlier attempt runs")
                if ending == "cancelled":
                    self.cancel(earlier)
                else:
                    self.gate.set()
                self.join_stage(earlier_thread, "earlier")
                if ending == "succeeded":
                    key = self.outcome(earlier)["images"][0]["key"]
                    self.site.docker.untag_image(imagestore.image_reference(key))
                else:
                    self.assertEqual(self.outcome(earlier)["error"]["details"]["reason"], "cancelled")

                self.gate.clear()
                self.exit_codes["app"] = 1
                replacement = self.stage(self.site, folders)
                waiter = self.stage(self.other, folders)
                preparing, resume = threading.Event(), threading.Event()
                fence = imagebuilder._fence

                def hold_preparation(ctx, job, attempt):
                    preparing.set()
                    resume.wait()
                    fence(ctx, job, attempt)

                with mock.patch.object(imagebuilder, "_fence", hold_preparation):
                    try:
                        replacement_thread = start(replacement)
                        self.assertTrue(preparing.wait(10), "the replacement holds the key before publishing an attempt")
                        waiter_thread = start(waiter, self.other)
                        self.waiting(waiter, self.other)
                    finally:
                        resume.set()
                        self.gate.set()
                    self.join_stage(replacement_thread, "replacement")
                    self.join_stage(waiter_thread, "waiter")
                self.assertEqual(self.outcome(waiter, self.other)["error"]["code"], "image_build_failed")
                self.assertEqual(len(self.building) - before, 2)

    def test_a_waiter_uses_the_image_published_after_its_lead_failed(self):
        self.image(ALPINE)
        self.exit_codes["app"] = 1
        folders = app(74)
        lead = self.stage(self.site, folders)
        waiter = self.stage(self.other, folders)
        lead_thread = self.start(lead)
        self.until(lambda: self.building, "buildctl runs")
        sleeping, resume = threading.Event(), threading.Event()
        make_context = self.other.context

        def wait_between_lock_attempts(root, site_config):
            ctx = make_context(root, site_config)
            sleep = ctx.sleep

            def suspend(seconds):
                if self.mode(waiter, self.other) == "waiting":
                    sleeping.set()
                    resume.wait(10)
                else:
                    sleep(seconds)

            ctx.sleep = suspend
            return ctx

        try:
            with mock.patch.object(self.other, "context", wait_between_lock_attempts):
                waiter_thread = self.start(waiter, self.other)
            self.assertTrue(sleeping.wait(10), "the waiter reached the held lock")
            self.gate.set()
            self.stops(lead_thread)
            self.assertEqual(self.outcome(lead)["error"]["code"], "image_build_failed")
            self.exit_codes["app"] = 0
            retry = self.stage(self.site, folders)
            self.execute(retry)
            published = self.outcome(retry)["images"][0]
        finally:
            resume.set()
        self.stops(waiter_thread)
        outcome = self.outcome(waiter, self.other)
        self.assertNotIn("error", outcome)
        waited = outcome["images"][0]
        self.assertEqual((waited["result"], waited["image_id"]), ("waited", published["image_id"]))

    def test_a_waiter_past_its_limit_ends_at_once_with_the_build_so_far_and_the_build_goes_on(self):
        self.image(ALPINE)
        # Play the captured start of the first numbered step before letting buildctl wait.
        lines = SUCCESS.splitlines(keepends=True)
        end = next(i + 1 for i, line in enumerate(lines)
                   if any(vertex["name"].startswith("[prep 1/2]") and vertex.get("started")
                          for vertex in json.loads(line).get("vertexes", ())))
        self.early_stream["app"] = b"".join(lines[:end])
        self.stream["app"] = b"".join(lines[end:])
        lead = self.stage(self.site, app(70))
        short = self.stage(self.other, app(70), timeout=60)
        patient = self.stage(self.site, app(70))
        lead_thread = self.start(lead)
        self.until(lambda: self.building, "buildctl runs")
        short_thread, patient_thread = self.start(short, self.other), self.start(patient)
        self.waiting(short, self.other)
        self.waiting(patient)
        self.site.clock.advance(30)
        self.beat((lead, self.site), (short, self.other), (patient, self.site))
        self.site.clock.advance(30)
        self.stops(short_thread)
        self.assertTrue(lead_thread.is_alive())
        error = self.outcome(short, self.other)["error"]
        self.assertEqual((error["code"], error["details"]["mode"], error["details"]["started_steps"]),
                         ("image_build_timeout", "wait", True))
        with self.on(self.other):
            log = self.ok(short, "--log", "--folder", "app", "--offset", "0", "--max-bytes", str(1 << 20))
        snapshot = base64.b64decode(log["data_b64"])
        self.assertIn(b"the build it waits for, so far:", snapshot)
        self.assertIn(b"[prep 1/2] RUN echo prep", snapshot)
        self.beat((lead, self.site), (patient, self.site))
        self.gate.set()
        lead_thread.join(10)
        patient_thread.join(10)
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(self.outcome(lead)["images"][0]["result"], "built")
        self.assertEqual(self.outcome(patient)["images"][0]["result"], "waited")

    def test_a_waiter_past_its_limit_before_the_build_started_its_steps_says_so(self):
        self.image(ALPINE)
        _, key = self.key_of(app(71))
        with self.store().key_lock(key):  # the holder is still resolving: no attempt yet
            grant = self.stage(self.site, app(71), timeout=60)
            thread = self.start(grant)
            self.waiting(grant)
            self.site.clock.advance(30)
            self.beat((grant, self.site))
            self.site.clock.advance(30)
            self.stops(thread)
        error = self.outcome(grant)["error"]
        self.assertEqual((error["code"], error["details"]["mode"], error["details"]["started_steps"]),
                         ("image_build_timeout", "wait", False))
        self.assertIn("had not started its steps", error["message"])

    def test_waiters_that_leave_neither_stop_nor_restart_the_build(self):
        self.image(ALPINE)
        lead = self.stage(self.site, app(72))
        cancelled, closed = self.stage(self.other, app(72)), self.stage(self.site, app(72))
        lead_thread = self.start(lead)
        self.until(lambda: self.building, "buildctl runs")
        attempt = self.store().read_attempt(self.attempts[0]["key"])
        threads = [self.start(cancelled, self.other), self.start(closed)]
        self.waiting(cancelled, self.other)
        self.waiting(closed)
        self.cancel(cancelled, self.other)
        store.close_grant(self.site.root, closed["grant_id"])  # the release's first step: the open marker goes
        for thread in threads:
            self.stops(thread)
        self.assertEqual(self.outcome(cancelled, self.other)["error"]["details"]["reason"], "cancelled")
        closed_error = imagestage.read_record(self.site.root, closed["grant_id"])["outcome"]["error"]
        self.assertEqual((closed_error["code"], closed_error["details"]["reason"]),
                         ("image_grant_closed", "grant_closed"))
        self.assertTrue(lead_thread.is_alive())
        self.assertEqual(self.store().read_attempt(self.attempts[0]["key"]), attempt)
        self.gate.set()
        lead_thread.join(10)
        self.assertEqual(len(self.attempts), 1)
        outcome = self.outcome(lead)
        self.assertEqual(outcome["images"][0]["result"], "built")


class WindowTest(LeadCase):
    def test_a_poll_again_after_one_lost_at_59_seconds_joins_the_same_stage(self):
        self.image(ALPINE)
        grant = self.stage(self.site, app(80))
        thread = self.start(grant)
        self.until(lambda: self.building, "buildctl runs")
        stage_id = imagestage.read_record(self.site.root, grant["grant_id"])["stage_id"]
        spawned = len(self.spawned)
        self.site.clock.advance(59)  # the answer of a poll here never reached the client: it asks again
        answer = self.poll(grant)
        self.assertEqual((answer["stage_id"], answer["state"]), (stage_id, "running"))
        self.assertEqual(len(self.spawned), spawned)  # its executor lives: no other is started
        self.gate.set()
        thread.join(10)
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(self.poll(grant)["outcome"]["images"][0]["result"], "built")


class ForeignStageTest(LeadCase):
    def test_a_grant_reads_and_cancels_no_stage_but_its_own(self):
        self.image(ALPINE)
        owner = self.stage(self.site, app(90))
        waiter = self.stage(self.site, app(90))
        bare = self.grant()  # a grant with no stage
        intruder = self.grant()
        owner_thread = self.start(owner)
        self.until(lambda: self.building, "buildctl runs")
        waiter_thread = self.start(waiter)
        self.waiting(waiter)
        for arguments in (("--poll",), ("--log", "--folder", "app", "--offset", "0", "--max-bytes", "64"),
                          ("--cancel",)):
            with self.subTest(arguments[0]):
                answers = []
                for target in (owner, bare):
                    forged = dict(target, token=intruder["token"])  # its own valid token, another grant
                    code, document, _ = self.command(forged, *arguments)
                    answers.append((code, document["error"]["code"], document["error"]["message"]))
                self.assertNotEqual(answers[0][0], 0)
                self.assertEqual(answers[0], answers[1])  # a stage of another grant is as if there were none
        self.assertFalse(imagestage.read_record(self.site.root, owner["grant_id"])["cancel"])
        self.gate.set()
        owner_thread.join(10)
        waiter_thread.join(10)
        for grant in (owner, waiter):
            outcome = self.poll(grant)["outcome"]
            self.assertIn(outcome["images"][0]["result"], ("built", "waited"))
            log = self.ok(grant, "--log", "--folder", "app", "--offset", "0", "--max-bytes", "64")
            self.assertTrue(log["data_b64"])


if __name__ == "__main__":
    import unittest
    unittest.main()
