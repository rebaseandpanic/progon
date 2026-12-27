"""A root that leaves the source store off (server.toml's defaults) answers as it did before the store existed, and
never touches the store (protocol §2 "Source store", §3)."""

import errno
import json
import os

from progon_server import imagestore
from tests import test_sourceroom
from tests.support import MIB, failing_open, make_tar
from tests.test_sourceroom import FLOOR, SourceRoomCase

# The answers of today's server, written out: the keys of each, and the fixed values.
ACQUIRE_KEYS = {"ok", "grant_id", "token", "workdir", "activation_deadline", "features", "replayed"}
FEATURES = ["export_paths", "token_stdin", "report", "stats", "repository", "pool_status", "wait_announce",
            "stats_week", "drain_no_wait"]
STATUS_KEYS = {"ok", "room", "capacity", "active_grants", "own", "draining", "network_ipv6", "image_build", "features",
               "now", "host", "grants", "waiting", "waiting_incomplete",
               "disk_refusal", "room_provisional"}
START_KEYS = {"ok", "container_id", "started_at", "lease_deadline", "replayed"}
DIAGNOSTICS_KEYS = {"ok", "grant_id", "state", "events", "refusal_digest", "containers", "containers_dropped",
                    "oom_killed_total", "last_oom_container"}
UPLOADED_KEYS = {"files", "bytes", "at"}


class TurnedOffTest(SourceRoomCase):

    key = test_sourceroom.UploadEntryTest.key
    images = test_sourceroom.UploadEntryTest.images

    def setUp(self):
        self.site = site = self.make_site(enabled=False)
        site.docker.info["DockerRootDir"] = str(site.root)
        (site.image_store / "format").write_text("%d\n" % imagestore.FORMAT)
        (site.image_store / "anchor.json").write_text(json.dumps({"daemon_id": site.docker.info["ID"],
                                                                  "path": str(site.image_store)}))
        self.bound = imagestore.Store(site.image_store, site.docker.info["ID"])
        self.fact = {}

    def test_every_answer_is_todays_and_the_store_is_never_made(self):  # row 56
        site = self.site
        for n in (1, 2, 3):
            self.key(n, MIB)
        self.leave(site, FLOOR + MIB)  # 2 MiB short of the grant's budget: the images make it up
        code, grant = site.acquire(key="off", disk="3")
        self.assertEqual(code, 0, grant)
        self.assertEqual(set(grant), ACQUIRE_KEYS)
        self.assertEqual((grant["features"], grant["replayed"]), (FEATURES, False))
        self.assertEqual(set(site.ok(site.call("status", "--owner", "someone"))), STATUS_KEYS)
        images = self.images()
        self.assertEqual(len(images), 3)
        document = site.ok(site.call("upload", *site.cred(grant), stdin=make_tar([("main.py", "file", b"print(1)\n")])))
        self.assertEqual(document, {"ok": True, "files": 1, "bytes": 9})
        with failing_open(lambda path: "/.upload-" in path, errno.ENOSPC):
            code, document, _ = site.call("upload", *site.cred(grant), stdin=make_tar([("x.py", "file", b"x\n")]))
        self.assertEqual((code, document["error"]["code"], document["error"]["details"]),
                         (12, "internal_error", {"type": "OSError"}))
        self.assertEqual(self.images(), images)  # no image evicted for the upload
        record = site.stored(grant)
        self.assertNotIn("source_op", record)
        self.assertEqual(set(record["uploaded"]), UPLOADED_KEYS)
        self.assertFalse([event for event in record["events"] if event["kind"].startswith("source_store")])
        started = site.ok(site.start(grant))
        self.assertEqual(set(started), START_KEYS)
        diagnostics = site.ok(site.call("diagnostics", *site.cred(grant)))
        self.assertEqual(set(diagnostics), DIAGNOSTICS_KEYS)
        self.assertEqual(site.ok(site.call("release", *site.cred(grant))), {"ok": True, "state": "released"})
        self.assertFalse(os.path.lexists(site.source_store))
