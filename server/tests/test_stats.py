"""`stats` (protocol §3): its sources read in order, a grant merged from them once, coverage, belonging to a base,
the window and the day of a grant by its end."""

import datetime
import errno
import fcntl
import json
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from progon_server import admission, config, history, stats, store
from progon_server.errors import ProgonError

from tests.support import SERVER_TOML, Site, failing_open

DAY = 86400
GID = "%032x"


def at(text):
    """Epoch seconds of `YYYY-MM-DDTHH:MM:SSZ`."""
    return store.epoch(text)


def facts(**overrides):
    """The facts of an ended grant as a `grant` line carries them."""
    line = {"owner": "alice", "project": "demo", "run_kind": "unit", "cpu": 2, "memory_mib": 2048,
            "disk_mib": 1024, "acquired_at": "2027-01-10T10:00:00Z", "started": True,
            "started_at": "2027-01-10T10:00:05Z", "finished_at": "2027-01-10T10:01:00Z",
            "ended_at": "2027-01-10T10:01:05Z", "end": "released", "exit_code": 0, "oom": False, "oom_total": 0,
            "cleanup_pending": False, "broker_refusals": 0, "broker_refusals_incomplete": False,
            "preparation_seconds": {}}
    line.update(overrides)
    return line


def grant_line(gid, fseq=1, **overrides):
    line = facts(**overrides)
    line.update(v=history.VERSION, kind="grant", grant_id=gid, fseq=fseq, written_at=line["ended_at"])
    return line


def update_line(gid, fseq, **changed):
    return dict(changed, v=history.VERSION, kind="update", grant_id=gid, fseq=fseq, written_at="2027-01-12T00:00:00Z")


def outcome_line(gid, at_text, oseq, verdict, base="alice"):
    return {"v": history.VERSION, "kind": "outcome", "grant_id": gid, "at": at_text, "oseq": oseq,
            "written_at": at_text, "verdict": verdict, "waited_seconds": 0, "base": base}


def refusal_line(at_text):
    return {"v": history.VERSION, "kind": "refusal", "at": at_text, "owner": "alice", "project": "demo", "cpu": 2,
            "memory_mib": 2048, "disk_mib": 1024, "refusal": "cpu", "resources": {}}


class StatsSite(Site):
    """A root whose history `stats` reads as the test writes it: `meta.json` and month files by hand."""

    def ctx(self):
        return self.context(self.root, config.load(self.root))

    def collect(self, since, base=None):
        return stats.collect(self.ctx(), since, base)

    def meta(self, enabled_at, months):
        history.history_dir(self.root).mkdir(mode=0o700, parents=True, exist_ok=True)
        store.write_json(history.meta_path(self.root), {"enabled_at": enabled_at, "months": months})

    def write_month(self, month, lines, raw=b""):
        history.history_dir(self.root).mkdir(mode=0o700, parents=True, exist_ok=True)
        data = b"".join(json.dumps(line, ensure_ascii=False).encode("utf-8") + b"\n" for line in lines) + raw
        history.month_path(self.root, month).write_bytes(data)


def by_id(result):
    return {grant["grant_id"]: grant for grant in result["grants"]}


class SourcesTest(unittest.TestCase):
    """Records first, the sampler, then the history: a grant gc moves and deletes in between is counted once, with the
    history's latest facts and outcome (SC-023, SC-017)."""

    def test_stats_reads_capacity_without_sampling_dynamic_admission(self):
        site = StatsSite(self)
        ctx = site.ctx()

        def dynamic_sample(*args):
            self.fail("stats sampled dynamic admission")

        ctx.sampler = dynamic_sample
        document = stats.build(ctx, site.clock() - DAY, None, False)
        self.assertEqual(document["capacity"], admission.static_capacity(site.sample, ctx.config.reserve))

    def test_stats_reads_static_cpu_memory_and_filesystem_totals(self):
        site = StatsSite(self)
        ctx = site.ctx()
        ctx.capacity_sampler = admission.sample_capacity

        def statvfs(path):
            self.assertEqual(path, site.root)
            return SimpleNamespace(f_blocks=65536, f_frsize=4096, f_bavail=8192)

        ctx.statvfs = statvfs
        for cores, expected in ((8, 8), (None, 1)):
            with self.subTest(cores=cores), mock.patch.object(admission.os, "cpu_count", return_value=cores), \
                    mock.patch.object(admission, "_meminfo", return_value={"MemTotal": 16 * 1024 * 1024}):
                document = stats.build(ctx, site.clock() - DAY, None, False)
                totals = admission.HostCapacity(expected, 16 * 1024, 256)
                self.assertEqual(document["capacity"], admission.static_capacity(totals, ctx.config.reserve))

    def test_a_grant_moved_and_deleted_between_the_records_and_the_history_is_counted_once_and_latest(self):
        site = StatsSite(self)
        site.spawned = []
        grant = site.grant()
        gid = grant["grant_id"]
        site.ok(site.start(grant))
        fixture = site.docker.add_container(store.name_prefix(gid) + "fixture",
                                            {"progon.grant": gid, "progon.owner": "alice"}, status="exited")
        real_remove, left = site.docker.remove_container, [1]

        def remove(ref):  # the first cleanup cannot remove the fixture: cleanup stays pending
            if ref == fixture and left[0]:
                left[0] -= 1
                return
            real_remove(ref)

        site.docker.remove_container = remove
        site.clock.advance(10_000)  # past the lease
        site.call("wait", *site.cred(grant), "--seconds", "0")
        site.ok(site.call("report", *site.cred(grant), "--verdict", "GREEN", "--waited-seconds", "3",
                          "--base", "alice"))
        record = site.stored(grant)
        self.assertTrue(record["cleanup_pending"])
        self.assertTrue(record["history_mark"]["facts"]["cleanup_pending"])
        site.clock.advance(5)  # the grant ended before the moment of the query: its window is [since, now)
        since = site.clock() - DAY
        seen = []

        def sampler(ctx):  # after the records are read, before the history is
            seen.append([r["grant_id"] for r in store.list_grants(ctx.root)])
            site.docker.containers[fixture]["State"]["OOMKilled"] = True
            site.clock.advance(8 * DAY)  # past retention_days: gc deletes the record
            site.ok(site.call("report", *site.cred(grant), "--verdict", "FAILED", "--waited-seconds", "3",
                              "--base", "alice"))
            swept = site.ok(site.call("gc"))  # the pending cleanup finishes in one pass, the record goes in the next
            self.assertIn({"grant_id": gid, "action": "cleaned"}, swept["removed"])
            swept = site.ok(site.call("gc"))
            self.assertIn({"grant_id": gid, "action": "deleted"}, swept["removed"])
            self.assertIsNone(site.stored(grant))
            return site.sample

        ctx = site.ctx()
        now = ctx.now()
        ctx.capacity_sampler = sampler
        result = stats.collect(ctx, since, "alice")
        self.assertEqual(seen, [[gid]])
        self.assertEqual(result["now"], now)
        self.assertEqual([g["grant_id"] for g in result["grants"]], [gid])
        merged = result["grants"][0]
        self.assertEqual((merged["cleanup_pending"], merged["oom"], merged["outcome"]["verdict"],
                          merged["outcome"]["oseq"]), (False, True, "FAILED", 2))
        self.assertFalse(merged["live"])
        self.assertTrue(stats.ended_in(merged, since, now))

    def test_a_corrupt_record_is_state_corrupt(self):
        site = StatsSite(self)
        site.spawned = []
        grant = site.grant()
        store.grant_path(site.root, grant["grant_id"]).write_text("{broken")
        with self.assertRaises(ProgonError) as caught:
            site.collect(site.clock() - DAY)
        self.assertEqual(caught.exception.code, "state_corrupt")

    def test_a_line_longer_than_2_kib_with_wide_characters_is_counted_whole(self):
        site = StatsSite(self)
        owner, project = "\U0001F600" * 300, "\U0001F601" * 300  # the history keeps a line whole, any length
        line = grant_line(GID % 1, owner=owner, project=project)
        site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        site.write_month("2027-01", [line])
        self.assertGreater(len(json.dumps(line, ensure_ascii=False).encode("utf-8")), 2048)
        merged = by_id(site.collect(at("2027-01-08T00:00:00Z"), owner))[GID % 1]
        self.assertEqual((merged["owner"], merged["project"], merged["mine"]), (owner, project, True))


class MergeTest(unittest.TestCase):
    """Facts by rank, outcomes by (at, oseq) (protocol §3 `stats`)."""

    def setUp(self):
        self.site = StatsSite(self)
        self.site.spawned = []
        grant = self.site.grant()
        self.site.ok(self.site.call("release", *self.site.cred(grant)))
        self.record = self.site.stored(grant)
        self.gid = grant["grant_id"]
        self.facts = history.facts(self.site.root, self.record)

    def merged(self, record, lines):
        return stats.merge(self.site.root, [record] if record else [], lines)[0]

    def with_mark(self, fseq, mark_facts, **record_fields):
        record = dict(self.record, **record_fields)
        record["history_mark"] = {"fseq": fseq, "facts": mark_facts, "outcome_oseq": None, "files": []}
        return record

    def line(self, fseq, **overrides):
        return dict(self.facts, **overrides, v=history.VERSION, kind="grant", grant_id=self.gid, fseq=fseq,
                    written_at=self.facts["ended_at"])

    def test_of_two_lines_of_one_rank_the_later_one_wins(self):
        merged = self.merged(None, [self.line(1, cleanup_pending=True, oom=False),
                                    self.line(1, cleanup_pending=False, oom=True)])
        self.assertEqual((merged["cleanup_pending"], merged["oom"]), (False, True))

    def test_a_later_update_line_wins_over_a_record_that_equals_its_mark(self):
        pending = dict(self.facts, cleanup_pending=True)
        record = self.with_mark(1, pending, cleanup_pending=True)
        merged = self.merged(record, [self.line(1, cleanup_pending=True),
                                      update_line(self.gid, 2, cleanup_pending=False)])
        self.assertFalse(merged["cleanup_pending"])

    def test_a_record_that_changed_since_its_mark_wins_until_a_newer_line_exists(self):
        record = self.with_mark(1, dict(self.facts), cleanup_pending=True)
        merged = self.merged(record, [self.line(1)])
        self.assertTrue(merged["cleanup_pending"])

    def test_at_an_equal_rank_the_line_wins(self):
        record = self.with_mark(1, dict(self.facts))
        merged = self.merged(record, [self.line(1, exit_code=9)])
        self.assertEqual(merged["exit_code"], 9)

    def test_a_line_of_the_next_fseq_wins_over_a_changed_record(self):
        mark = dict(self.facts, exit_code=1)
        record = self.with_mark(1, mark, exit_code=3)
        self.assertEqual(history.facts(self.site.root, record)["exit_code"], 3)
        merged = self.merged(record, [self.line(1, exit_code=1), update_line(self.gid, 2, exit_code=7)])
        self.assertEqual(merged["exit_code"], 7)

    def test_a_fact_an_update_does_not_carry_comes_from_the_earlier_line(self):
        merged = self.merged(None, [self.line(1, project="other", exit_code=1),
                                    update_line(self.gid, 2, exit_code=2)])
        self.assertEqual((merged["project"], merged["exit_code"]), ("other", 2))

    def test_the_outcome_is_the_greatest_at_then_oseq_whatever_carries_it(self):
        moment = "2027-01-15T07:00:00Z"
        later = "2027-01-15T07:00:01Z"
        for record_outcome, line_outcome, verdict in (
                ((moment, 1, "R"), (moment, 2, "L"), "L"),
                ((moment, 2, "R"), (moment, 1, "L"), "R"),
                ((moment, 2, "R"), (later, 1, "L"), "L"),
                ((later, 1, "R"), (moment, 2, "L"), "R")):
            for lines_first in (True, False):
                with self.subTest(record=record_outcome, line=line_outcome, lines_first=lines_first):
                    record = dict(self.record, client_outcome={
                        "at": record_outcome[0], "oseq": record_outcome[1], "verdict": record_outcome[2],
                        "waited_seconds": 0, "base": "alice"})
                    lines = [self.line(1), outcome_line(self.gid, *line_outcome)]
                    if not lines_first:
                        lines.reverse()
                    self.assertEqual(self.merged(record, lines)["outcome"]["verdict"], verdict)
        embedded = self.line(1)
        embedded["outcome"] = {"at": later, "oseq": 1, "verdict": "IN", "waited_seconds": 0, "base_cut": 0}
        merged = self.merged(None, [outcome_line(self.gid, moment, 2, "OUT"), embedded])
        self.assertEqual((merged["outcome"]["verdict"], merged["outcome"]["base"]), ("IN", "alice"))


class CoverageTest(unittest.TestCase):
    """What the history and the records cover of the window (FR-006, SC-011, SC-024). The clock: 2027-01-15T08:00Z;
    retention_days 7, history_months 6."""

    def setUp(self):
        self.site = StatsSite(self)
        self.now = self.site.clock()
        self.assertEqual(store.iso(self.now), "2027-01-15T08:00:00Z")

    def coverage(self, since):
        result = self.site.collect(since)
        return result, result["coverage"]

    def test_a_quiet_root_enabled_in_the_window_is_a_measured_zero_from_its_union(self):
        enabled = self.now - 2 * DAY
        self.site.meta(store.iso(enabled), [])
        result, cover = self.coverage(self.now - 30 * DAY)
        self.assertEqual(result["grants"], [])
        self.assertEqual(result["refusals"], [])
        self.assertEqual(cover["data_since"], store.iso(self.now - 7 * DAY))
        self.assertEqual(cover["history"]["since"], store.iso(enabled))
        self.assertEqual(cover["refusals"]["since"], store.iso(enabled))
        self.assertEqual(cover["incomplete"], [])

    def test_history_enabled_before_the_window_with_a_quiet_first_month_covers_it(self):
        self.site.meta("2026-10-01T00:00:00Z", ["2026-10"])
        self.site.write_month("2026-10", [refusal_line("2026-10-02T00:00:00Z")])
        result, cover = self.coverage(at("2026-12-20T00:00:00Z"))
        self.assertIsNone(cover["data_since"])
        self.assertEqual((cover["incomplete"], result["grants"], result["refusals"]), ([], [], []))
        self.assertEqual(cover["refusals"]["since"], "2026-12-20T00:00:00Z")

    def test_history_enabled_in_a_window_the_records_cover_marks_only_the_refusals(self):
        enabled = self.now - 2 * DAY
        self.site.meta(store.iso(enabled), [])
        _, cover = self.coverage(self.now - 5 * DAY)
        self.assertIsNone(cover["data_since"])
        self.assertEqual(cover["refusals"]["since"], store.iso(enabled))

    def test_history_enabled_before_its_retention_covers_from_the_retention(self):
        self.site.meta("2025-01-01T00:00:00Z", [])
        _, cover = self.coverage(at("2026-01-01T00:00:00Z"))
        self.assertEqual(cover["history"]["since"], "2026-07-01T00:00:00Z")
        self.assertEqual(cover["data_since"], "2026-07-01T00:00:00Z")

    def test_a_quiet_month_between_months_with_events_is_zero_without_a_mark(self):
        self.site.meta("2026-11-01T00:00:00Z", ["2026-11", "2027-01"])
        self.site.write_month("2026-11", [grant_line(GID % 1, ended_at="2026-11-20T00:00:00Z"),
                                          refusal_line("2026-11-21T00:00:00Z")])
        self.site.write_month("2027-01", [grant_line(GID % 2, ended_at="2027-01-02T00:00:00Z")])
        result, cover = self.coverage(at("2026-11-01T00:00:00Z"))
        self.assertEqual(sorted(by_id(result)), [GID % 1, GID % 2])
        self.assertEqual(len(result["refusals"]), 1)
        self.assertEqual((cover["incomplete"], cover["data_since"], cover["refusals"]["incomplete_months"]),
                         ([], None, []))

    def test_a_written_month_whose_file_is_missing_or_unreadable_is_incomplete_not_zero(self):
        self.site.meta("2026-11-01T00:00:00Z", ["2026-11", "2026-12", "2027-01"])
        self.site.write_month("2027-01", [refusal_line("2027-01-02T00:00:00Z")])
        self.site.write_month("2026-12", [refusal_line("2026-12-02T00:00:00Z")])
        unreadable = str(history.month_path(self.site.root, "2026-12"))
        with failing_open(lambda path: path == unreadable, errno.EACCES):
            result, cover = self.coverage(at("2026-11-01T00:00:00Z"))
        self.assertEqual(cover["incomplete"], [
            {"month": "2026-11", "source": "history", "reason": "missing"},
            {"month": "2026-12", "source": "history", "reason": "unreadable"}])
        self.assertEqual(cover["refusals"]["incomplete_months"], ["2026-11", "2026-12"])
        self.assertEqual([line["at"] for line in result["refusals"]], ["2027-01-02T00:00:00Z"])

    def test_without_the_history_refusals_are_not_measured(self):
        _, cover = self.coverage(self.now - 3 * DAY)
        self.assertIsNone(cover["refusals"])
        self.assertEqual((cover["history"]["since"], cover["incomplete"]), (None, []))

    def test_a_month_file_removed_while_stats_reads_is_incomplete(self):
        self.site.meta("2026-12-01T00:00:00Z", ["2026-12", "2027-01"])
        self.site.write_month("2026-12", [grant_line(GID % 1, ended_at="2026-12-20T00:00:00Z")])
        self.site.write_month("2027-01", [])
        ctx = self.site.ctx()

        def sampler(ctx):
            os.unlink(history.month_path(self.site.root, "2026-12"))
            return self.site.sample

        ctx.capacity_sampler = sampler
        result = stats.collect(ctx, at("2026-12-01T00:00:00Z"), None)
        self.assertEqual(result["grants"], [])
        self.assertEqual(result["coverage"]["incomplete"],
                         [{"month": "2026-12", "source": "history", "reason": "missing"}])

    def test_skipped_lines_are_counted(self):
        self.site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        self.site.write_month("2027-01", [grant_line(GID % 1, ended_at="2027-01-02T00:00:00Z")],
                              raw=b"{broken\n" + json.dumps({"v": 99, "kind": "grant"}).encode() + b"\n{\"v\":1")
        result, cover = self.coverage(at("2027-01-01T00:00:00Z"))
        self.assertEqual((len(result["grants"]), cover["skipped_lines"]), (1, 2))

    def test_stats_skips_parseable_rows_with_invalid_fields(self):
        good, bad = GID % 1, GID % 2
        fields = (("owner", []), ("project", []), ("repository", []), ("run_kind", []), ("end", []),
                  ("acquired_at", "invalid"), ("started_at", "invalid"), ("finished_at", "invalid"),
                  ("ended_at", "invalid"), ("cpu", -1), ("memory_mib", True), ("disk_mib", 1 << 63),
                  ("oom_total", -1), ("broker_refusals", -1), ("started", 1), ("oom", 1),
                  ("cleanup_pending", 1), ("broker_refusals_incomplete", 1),
                  ("preparation_seconds", {"pull": -1}), ("exit_code", True), ("outcome", []), ("fseq", 0))
        refused_at = "2027-01-10T10:00:00Z"
        outcome = outcome_line(good, "2027-01-10T10:02:00Z", 1, "GREEN")
        bad_outcomes = (("oseq", 0), ("verdict", {}), ("base", []), ("base_cut", -1),
                        ("waited_seconds", -1), ("passed", -1), ("failed", -1), ("skipped", -1), ("other", -1))
        invalid = [grant_line(bad, **{key: value}) for key, value in fields]
        invalid += [dict(outcome, **{key: value}) for key, value in bad_outcomes]
        invalid += [dict(refusal_line(refused_at), refusal=[]), refusal_line("invalid"),
                    grant_line([], fseq=1), update_line(bad, 2, preparation_seconds=[])]
        self.site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        self.site.write_month("2027-01", [grant_line(good, future_field={"x": 1}), *invalid])
        result = self.site.ok(self.site.call("stats", "--since", "2027-01-01T00:00:00Z", "--full"))
        self.assertEqual([row["grant_id"] for row in result["grants"]], [good])
        self.assertEqual(result["coverage"]["skipped_lines"], len(invalid))
        self.assertEqual(result["with_outcome"], 0)

    def test_stats_skips_history_outcomes_above_the_report_wait_limit(self):
        limit = 30 * 86400
        good, bad = GID % 1, GID % 2
        ended = "2027-01-10T10:00:00Z"
        accepted = {"at": ended, "oseq": 1, "verdict": "GREEN", "waited_seconds": limit, "base": "alice"}
        invalid = dict(outcome_line(good, ended, 2, "FAILED"), waited_seconds=10 ** 400)
        self.site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        self.site.write_month("2027-01", [
            grant_line(good, ended_at=ended, outcome=accepted),
            grant_line(bad, ended_at=ended, outcome=dict(accepted, waited_seconds=limit + 1)),
            invalid,
        ])

        result = self.site.ok(self.site.call("stats", "--since", "2027-01-01T00:00:00Z", "--full"))

        self.assertEqual(result["coverage"]["skipped_lines"], 2)
        self.assertEqual((result["wait"]["n"], result["wait"]["max"]), (1, limit))
        [retained] = result["grants"]
        self.assertEqual((retained["grant_id"], retained["outcome"]["verdict"]), (good, "GREEN"))

    def test_stats_omits_an_invalid_wait_in_an_ended_record_and_keeps_its_other_measurements(self):
        site = self.site
        grant = site.grant()
        site.clock.advance(4)
        site.ok(site.start(grant))
        site.clock.advance(6)
        site.ok(site.call("release", *site.cred(grant)))
        site.clock.advance(1)
        record = site.stored(grant)
        limit = 30 * DAY
        cases = ((True, False), (-1, False), (10 ** 400, False), (limit + 1, False),
                 (0, True), (limit, True))

        for waited, valid in cases:
            with self.subTest(waited=waited):
                record["client_outcome"] = {"at": store.iso(site.clock()), "oseq": 1, "verdict": "GREEN",
                                            "base": "alice", "waited_seconds": waited, "passed": 4}
                store.write_grant(site.root, record)

                result = site.ok(site.call("stats", "--since", "2027-01-15T00:00:00Z", "--full"))

                [ended] = result["grants"]
                self.assertEqual(ended["grant_id"], grant["grant_id"])
                self.assertEqual(ended["outcome"]["passed"], 4)
                self.assertEqual(result["verdicts"]["green"], 1)
                self.assertEqual(result["preparation"]["max"], 4)
                self.assertEqual(result["wait"]["n"], int(valid))
                if valid:
                    self.assertEqual(result["wait"]["max"], waited)
                else:
                    self.assertNotIn("waited_seconds", ended["outcome"])


class BelongingTest(unittest.TestCase):
    """"You": the grants of the caller's base, confirmed by a client outcome or inferred from the owner (INV-3,
    SC-002, SC-003)."""

    def test_every_form_of_owner_and_outcome_belongs_as_the_convention_says(self):
        hex_id = "0123456789abcdef0123456789abcdef"
        long_base = "team/" + "x" * 200
        cases = [  # owner, the base of its outcome (None: no outcome), kind, mine
            ("team", None, stats.INFERRED, True),
            ("team/claude=a", None, stats.INFERRED, True),
            ("team/claude=a,host=b.c", None, stats.INFERRED, True),
            ("team/ci", None, stats.INFERRED, False),
            ("team/codex=x", "team/codex=x", stats.CONFIRMED, False),
            ("team/codex=x", None, stats.INFERRED, True),
            ("team/id-" + hex_id, None, stats.UNKNOWN, False),
            ("team/id-" + hex_id, "team", stats.CONFIRMED, True),
            (long_base[:100] + "/id-" + hex_id, long_base, stats.CONFIRMED, False),
            ("team/claude=" + "a" * 65, None, stats.INFERRED, False),
            ("teams", None, stats.INFERRED, False),
            ("team-x", "team-x", stats.CONFIRMED, False),
        ]
        site = StatsSite(self)
        lines = []
        for index, (owner, base, _, _) in enumerate(cases):
            line = grant_line(GID % index, owner=owner)
            if base is not None:
                line["outcome"] = {"at": "2027-01-10T10:02:00Z", "oseq": 1, "verdict": "GREEN",
                                   "waited_seconds": 0, "base": base}
            lines.append(line)
        site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        site.write_month("2027-01", lines)
        for caller in ("team", long_base):
            with self.subTest(caller=caller[:20]):
                grants = by_id(site.collect(at("2027-01-08T00:00:00Z"), caller))
                for index, (owner, base, kind, mine) in enumerate(cases):
                    expected = mine if caller == "team" else (base == long_base)
                    self.assertEqual((grants[GID % index]["belonging"], grants[GID % index]["mine"]),
                                     (kind, expected), owner[:40])
        self.assertEqual(stats.belonging("team/id-" + hex_id, None), (stats.UNKNOWN, None))
        self.assertEqual(stats.belonging("team/ci", None), (stats.INFERRED, "team/ci"))


class WindowTest(unittest.TestCase):
    """A grant is in the window and its day by the end of the grant, `[since, now)`, in UTC (SC-020)."""

    def test_the_end_of_the_grant_places_it_whatever_its_container_or_the_zone(self):
        grant = facts(acquired_at="2027-01-09T20:00:00Z", finished_at="2027-01-09T23:59:50Z",
                      ended_at="2027-01-10T00:00:10Z")
        ended = at(grant["ended_at"])
        self.assertTrue(stats.ended_in(grant, ended, ended + 1))
        self.assertFalse(stats.ended_in(grant, ended + 1, ended + 2))
        self.assertFalse(stats.ended_in(grant, ended - 10, ended))
        self.assertTrue(stats.ended_in(grant, at("2027-01-10T00:00:00Z"), at("2027-01-11T00:00:00Z")))
        self.assertFalse(stats.ended_in(grant, at("2027-01-09T00:00:00Z"), at("2027-01-10T00:00:00Z")))
        self.assertFalse(stats.ended_in(dict(grant, ended_at=None), 0, ended + 1))
        zone = os.environ.get("TZ")
        self.addCleanup(time.tzset)
        self.addCleanup(lambda: os.environ.__setitem__("TZ", zone) if zone is not None
                        else os.environ.pop("TZ", None))
        os.environ["TZ"] = "Asia/Tokyo"
        time.tzset()
        self.assertEqual(stats.utc_day(ended), "2027-01-10")
        self.assertEqual(stats.utc_day(at(grant["finished_at"])), "2027-01-09")
        self.assertEqual(stats.utc_day(at("2027-01-10T23:30:00Z")), "2027-01-10")
        local = datetime.datetime.fromtimestamp(at("2027-01-10T23:30:00Z")).strftime("%Y-%m-%d")
        self.assertEqual(local, "2027-01-11")  # the zone did take effect

    def test_collect_takes_a_grant_ended_in_the_window_and_keeps_one_ended_before_it_out(self):
        site = StatsSite(self)
        site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        site.write_month("2027-01", [
            grant_line(GID % 1, acquired_at="2027-01-01T00:00:00Z", ended_at="2027-01-10T00:00:10Z"),
            grant_line(GID % 2, acquired_at="2027-01-09T00:00:00Z", ended_at="2027-01-09T23:59:59Z")])
        since = at("2027-01-10T00:00:00Z")
        result = site.collect(since)
        inside = [g["grant_id"] for g in result["grants"] if stats.ended_in(g, since, result["now"])]
        self.assertEqual(inside, [GID % 1])


# ---- the document of one VM -----------------------------------------------------------

LABELS = {  # every label of client/docs/model.md "Verdict" -> its bucket
    "INFRASTRUCTURE FAILURE": "infra", "TIMEOUT": "timeout", "CANCELLED": "cancelled", "GREEN": "green",
    "FAILED": "failed", "CONFIGURATION ERROR": "configuration",
    "NOT GREEN (no test executed)": "not_green", "NOT GREEN (no mutant measured)": "not_green",
    "NOT GREEN (incomplete mutants)": "not_green", "NOT GREEN (incomplete tests)": "not_green",
    "BASELINE NOT CONFIRMED": "baseline_not_confirmed", "BASELINE NOT CONFIRMED (cannot tell)": "baseline_not_confirmed",
}
OTHER_LABELS = ("SOMETHING NEW", "NOT GREEN", "GREEN ", "BASELINE NOT CONFIRMED (maybe)", "infrastructure failure")
SINCE = "2027-01-08T00:00:00Z"


def with_outcome(line, verdict, waited=0, base="alice", at_text="2027-01-10T10:02:00Z", oseq=1):
    line["outcome"] = {"at": at_text, "oseq": oseq, "verdict": verdict, "waited_seconds": waited, "base": base}
    return line


def build(site, lines, full=False, base="alice", since=SINCE):
    site.meta("2027-01-01T00:00:00Z", ["2027-01"])
    site.write_month("2027-01", lines)
    return stats.build(site.ctx(), at(since), base, full)


def short_bytes(document):
    return json.dumps(document, sort_keys=True).encode()  # as the command line writes it


def cells(table, name):
    """{key: {side: (the buckets that are not zero, other labels, no_outcome)}} of a verdict table."""
    return {entry[name]: {side: ({k: v for k, v in entry[side]["verdicts"].items() if v},
                                 entry[side]["other_labels"], entry[side]["no_outcome"])
                          for side in ("started", "not_started")} for entry in table}


class SkeletonTest(unittest.TestCase):
    """An empty window still has every part of the document: zeros, `n = 0` and `null` (FR-007, SC-007)."""

    def test_a_window_without_grants_has_the_whole_skeleton(self):
        site = StatsSite(self)
        short = build(site, [])
        self.assertEqual(short["format"], 1)
        self.assertEqual(short["window"], {"since": SINCE, "now": "2027-01-15T08:00:00Z"})
        self.assertEqual(set(short["coverage"]), {"history", "records", "data_since", "incomplete", "skipped_lines",
                                                  "refusals"})
        self.assertEqual((short["ended"], short["live"], short["with_outcome"], short["oom"]), (0, 0, 0, 0))
        self.assertEqual(short["verdicts"], {name: 0 for name in stats.BUCKETS})
        self.assertEqual(set(short["verdicts"]), {"infra", "timeout", "cancelled", "green", "failed", "configuration",
                                                  "not_green", "baseline_not_confirmed", "other"})
        self.assertEqual(short["expired"], {"activation": 0, "lease": 0})
        self.assertEqual(short["mine"], {"confirmed": 0, "inferred": 0, "cpu_hours": 0})
        self.assertEqual(short["projects"], {"items": [], "rest": 0, "truncated": False})
        self.assertEqual(short["repositories"], {"items": [], "rest": 0, "truncated": False})
        for name in ("wait", "preparation", "run"):
            self.assertEqual((short[name]["n"], short[name]["max"], short[name]["exact"], short[name]["geometric"]),
                             (0, None, [], []))
            self.assertIsNone(stats.percentile(short[name], 0.5))
        self.assertEqual(short["capacity"], admission.static_capacity(site.sample, config.load(site.root).reserve))
        self.assertEqual(short["peaks"], {"cpu": 0, "memory_mib": 0, "disk_mib": 0, "grants": 0})
        full = stats.build(site.ctx(), at(SINCE), "alice", True)
        self.assertEqual({key: full[key] for key in short}, short)
        self.assertEqual((full["days"], full["verdicts_by_project"], full["verdicts_by_repository"],
                          full["verdicts_by_kind"], full["expired_by_project"], full["expired_by_repository"],
                          full["expired_by_kind"], full["refusals"], full["grants"]), ([],) * 9)
        self.assertEqual(full["usage"], {"by_base": [], "by_project": [], "by_repository": [], "by_kind": []})
        self.assertEqual(full["broker_refusals"], {"count": 0, "incomplete": False})

    def test_a_line_longer_than_2_kib_reaches_the_full_document_whole(self):
        site = StatsSite(self)
        owner, project = "\U0001F600" * 128, "\U0001F601" * 128
        full = build(site, [grant_line(GID % 1, owner=owner, project=project)], full=True)
        self.assertEqual([(g["owner"], g["project"]) for g in full["grants"]], [(owner, project)])
        self.assertEqual(full["coverage"]["skipped_lines"], 0)


class VerdictTest(unittest.TestCase):
    """Buckets by the exact label (decision 9), their denominator the grants with an outcome (SC-014, SC-012)."""

    def test_every_label_lands_in_its_bucket_and_any_other_is_other_kept_as_it_is(self):
        site = StatsSite(self)
        labels = list(LABELS) + list(OTHER_LABELS)
        lines = [with_outcome(grant_line(GID % index), label) for index, label in enumerate(labels)]
        short = build(site, lines)
        expected = {name: 0 for name in stats.BUCKETS}
        for label in LABELS.values():
            expected[label] += 1
        expected["other"] = len(OTHER_LABELS)
        self.assertEqual(short["verdicts"], expected)
        for label, name in LABELS.items():
            self.assertEqual(stats.bucket(label), name)
        full = stats.build(site.ctx(), at(SINCE), "alice", True)
        self.assertEqual(full["verdicts_by_project"][0]["started"]["other_labels"],
                         {label: 1 for label in OTHER_LABELS})

    def test_problem_verdicts_count_among_grants_with_an_outcome_oom_and_expiry_among_all(self):
        site = StatsSite(self)
        lines = [with_outcome(grant_line(GID % 0, end="expired:lease", oom=True), "TIMEOUT")]
        lines += [grant_line(GID % index, oom=index == 5, end="expired:activation" if index == 7 else "released",
                             started=index != 7) for index in range(1, 10)]
        short = build(site, lines)
        self.assertEqual((short["ended"], short["with_outcome"], short["verdicts"]["timeout"]), (10, 1, 1))
        self.assertEqual((short["oom"], short["expired"]), (2, {"activation": 1, "lease": 1}))

    def test_another_outcome_moves_the_grant_between_buckets(self):
        site = StatsSite(self)
        line = with_outcome(grant_line(GID % 1), "FAILED")
        before = build(site, [line])
        after = build(site, [line, outcome_line(GID % 1, "2027-01-10T10:03:00Z", 2, "GREEN")])
        self.assertEqual((before["ended"], before["verdicts"]["failed"], before["verdicts"]["green"]), (1, 1, 0))
        self.assertEqual((after["ended"], after["verdicts"]["failed"], after["verdicts"]["green"]), (1, 0, 1))

    def test_a_grant_that_never_started_is_among_the_not_started_with_its_verdict_or_none(self):
        site = StatsSite(self)
        site.spawned = []
        failed = site.grant(key="r1")  # its image preparation failed: never started, the client says INFRA
        site.ok(site.call("report", *site.cred(failed), "--verdict", "INFRASTRUCTURE FAILURE",
                          "--waited-seconds", "4", "--base", "alice"))
        site.ok(site.call("release", *site.cred(failed)))
        spare = site.grant(key="r2")  # a grant of a replayed request: never started, no outcome
        site.ok(site.call("release", *site.cred(spare)))
        ran = site.grant(key="r3")
        site.ok(site.start(ran))
        site.docker.finish(site.stored(ran)["run_container"], 0)
        site.ok(site.call("release", *site.cred(ran)))
        site.clock.advance(5)
        full = stats.build(site.ctx(), site.clock() - DAY, "alice", True)
        self.assertEqual(full["ended"], 3)
        self.assertEqual(cells(full["verdicts_by_project"], "project"), {"demo": {
            "started": ({}, {}, 1), "not_started": ({"infra": 1}, {}, 1)}})


class HoldingTest(unittest.TestCase):
    """Peaks and usage over the holding of grants in the window: `[acquired, end)`, a live one to `now` (SC-022)."""

    @staticmethod
    def held(acquired, ended=None, cpu=1, memory_mib=0, disk_mib=0, **fields):
        grant = {"acquired_at": store.iso(acquired), "ended_at": store.iso(ended) if ended is not None else None,
                 "live": ended is None, "cpu": cpu, "memory_mib": memory_mib, "disk_mib": disk_mib}
        grant.update(fields)
        return grant

    def test_the_peak_of_a_window_already_empty_is_its_occupancy_and_intervals_are_half_open(self):
        since, now = 1_000_000.0, 1_001_000.0
        a = self.held(since + 10, since + 20, cpu=2, memory_mib=100, disk_mib=10)
        b = self.held(since + 20, since + 30, cpu=3, memory_mib=50, disk_mib=300)
        c = self.held(since - 100, since + 5, cpu=1, memory_mib=70, disk_mib=5)
        self.assertEqual(stats.peaks([a, b, c], since, now), {"cpu": 3, "memory_mib": 100, "disk_mib": 300,
                                                              "grants": 1})
        self.assertEqual(stats.holding(c, since, now), (since, since + 5))
        for got, expected in zip(stats.usage(c, since, now), (5 / 3600, 70 / 1024 * 5 / 3600)):
            self.assertAlmostEqual(got, expected, places=12)
        e = self.held(since + 15, since + 25, cpu=1)
        self.assertEqual(stats.peaks([a, b, c, e], since, now)["cpu"], 4)
        self.assertEqual(stats.peaks([a, b, c, e], since, now)["grants"], 2)
        before = self.held(since - 50, since - 10, cpu=50)
        self.assertEqual(stats.peaks([before], since, now)["cpu"], 0)

    def test_a_live_grant_holds_to_the_moment_of_the_query(self):
        since, now = 1_000_000.0, 1_001_000.0
        live = self.held(now - 500, cpu=4, memory_mib=2048, disk_mib=1024)
        self.assertEqual(stats.holding(live, since, now), (now - 500, now))
        for got, expected in zip(stats.usage(live, since, now), (4 * 500 / 3600, 2 * 500 / 3600)):
            self.assertAlmostEqual(got, expected, places=12)
        self.assertEqual(stats.peaks([live], since, now), {"cpu": 4, "memory_mib": 2048, "disk_mib": 1024,
                                                           "grants": 1})

    def test_usage_is_cut_by_the_window_and_split_by_base_project_and_kind(self):
        site = StatsSite(self)
        lines = [
            with_outcome(grant_line(GID % 1, cpu=2, memory_mib=2048, acquired_at="2027-01-13T23:30:00Z",
                                    ended_at="2027-01-14T00:30:00Z", run_kind="unit", repository="r1"), "GREEN"),
            grant_line(GID % 2, owner="alice/claude=a", cpu=4, memory_mib=1024, acquired_at="2027-01-14T01:00:00Z",
                       ended_at="2027-01-14T01:15:00Z", run_kind="e2e", repository="r2"),
            grant_line(GID % 3, owner="bob", project="other", cpu=1, memory_mib=4096,
                       acquired_at="2027-01-14T02:00:00Z", ended_at="2027-01-14T03:00:00Z", run_kind="unit"),
        ]
        full = build(site, lines, full=True, since="2027-01-14T00:00:00Z")
        self.assertEqual(full["mine"], {"confirmed": 1, "inferred": 1, "cpu_hours": 2.0})
        self.assertEqual(full["usage"], {
            "by_base": [{"base": "alice", "belonging": "confirmed", "cpu_hours": 1.0, "gib_hours": 1.0},
                        {"base": "alice", "belonging": "inferred", "cpu_hours": 1.0, "gib_hours": 0.25},
                        {"base": "bob", "belonging": "inferred", "cpu_hours": 1.0, "gib_hours": 4.0}],
            "by_project": [{"project": "demo", "cpu_hours": 2.0, "gib_hours": 1.25},
                           {"project": "other", "cpu_hours": 1.0, "gib_hours": 4.0}],
            # a grant without a repository (an older client or server) is the null one, last
            "by_repository": [{"repository": "r1", "cpu_hours": 1.0, "gib_hours": 1.0},
                              {"repository": "r2", "cpu_hours": 1.0, "gib_hours": 0.25},
                              {"repository": None, "cpu_hours": 1.0, "gib_hours": 4.0}],
            "by_kind": [{"run_kind": "e2e", "cpu_hours": 1.0, "gib_hours": 0.25},
                        {"run_kind": "unit", "cpu_hours": 2.0, "gib_hours": 5.0}]})
        self.assertEqual(full["days"], [{"day": "2027-01-14", "grants": 3}])


class PreparationTest(unittest.TestCase):
    """The preparation of a grant is from the grant to its start (spec, terms): not the seconds of its image jobs."""

    def test_the_preparation_is_from_the_grant_to_its_start(self):
        site = StatsSite(self)
        lines = [
            # a cached image and a long upload: no image job, 150 s from the grant to the start
            grant_line(GID % 1, acquired_at="2027-01-10T10:00:00Z", started_at="2027-01-10T10:02:30Z",
                       preparation_seconds={}),
            # a pull of 3 s, the start 30 s after the grant
            grant_line(GID % 2, acquired_at="2027-01-10T10:00:00Z", started_at="2027-01-10T10:00:30Z",
                       preparation_seconds={"pull": 3}),
            # an image that failed to come: the grant never started, so it has no preparation
            grant_line(GID % 3, started=False, started_at=None, finished_at=None, preparation_seconds={"pull": 400}),
        ]
        document = build(site, lines)
        self.assertEqual(document["preparation"]["n"], 2)
        self.assertEqual(document["preparation"]["max"], 150)
        self.assertEqual(document["preparation"]["exact"], [])  # 30 and 150 are above 20: no 3 s, no 400 s
        self.assertEqual(sum(count for _, count in document["preparation"]["geometric"]), 2)
        self.assertEqual(stats.percentile(document["preparation"], 0.5), stats.percentile(
            stats.histogram([30, 150]), 0.5))

    def test_stats_reads_each_grants_image_jobs_before_history_is_written(self):
        from tests.test_release import held_history_lock, write_job

        site = StatsSite(self)
        first = site.grant(key="request-1")
        second = site.grant(key="request-2")
        for job, grant, end in (("a", first, "2027-01-10T10:00:03Z"),
                                ("b", second, "2027-01-10T10:00:11Z")):
            write_job(site.root, job * 24, grant["grant_id"], state="succeeded", kind="pull",
                      started_at="2027-01-10T10:00:00Z", finished_at=end)
        with held_history_lock(site.root):
            for grant in (first, second):
                site.ok(site.call("release", *site.cred(grant)))

        site.clock.advance(1)
        with mock.patch("progon_server.preparation.grant_jobs", side_effect=AssertionError("rescanned jobs")):
            report = stats.build(site.ctx(), site.clock() - DAY, None, True)
        rows = by_id(report)
        self.assertEqual(rows[first["grant_id"]]["preparation_seconds"], {"pull": 3})
        self.assertEqual(rows[second["grant_id"]]["preparation_seconds"], {"pull": 11})


class HistogramTest(unittest.TestCase):
    """Exact seconds up to 20 s, geometric buckets of α = 0.05 above; nearest-rank percentiles (NFR-2, SC-015)."""

    def close(self, value, exact):
        self.assertLessEqual(abs(value - exact), max(0.05 * exact, 1), (value, exact))

    def test_percentiles_of_literal_sets_are_the_nearest_rank_within_5_percent_or_a_second(self):
        sets = [  # values, p50, p95 (nearest rank, written out)
            ([0, 1, 1, 2, 3, 5, 8, 13, 20, 20], 3, 20),
            ([1, 1, 1, 1, 1, 20, 20, 20, 20, 20], 1, 20),
            ([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 25, 40, 61, 90, 150, 600, 3600, 86400, 604800, 2592000], 10, 604800),
            ([21, 25, 33, 47, 59, 77, 100, 250, 1000, 4000, 9000], 77, 9000),
            ([30] * 50 + [2000] * 50, 30, 2000),
        ]
        for values, p50, p95 in sets:
            with self.subTest(values=values[:4]):
                distribution = stats.histogram(values)
                self.assertEqual((distribution["n"], distribution["max"]), (len(values), max(values)))
                self.close(stats.percentile(distribution, 0.5), p50)
                self.close(stats.percentile(distribution, 0.95), p95)
                if p50 <= 20:
                    self.assertEqual(stats.percentile(distribution, 0.5), p50)

    def test_a_bucket_is_never_wider_than_alpha(self):
        for value in [20.5, 21, 22, 99, 1000, 12345, 86400, 2592000]:
            index = stats.bucket_index(value)
            upper = stats.EXACT_LIMIT * stats.GROWTH ** index
            self.assertGreaterEqual(upper, value)
            self.assertLessEqual(upper / value, 1.05 + 1e-9)
            self.assertTrue(index == 1 or stats.EXACT_LIMIT * stats.GROWTH ** (index - 1) < value)


class YouTest(unittest.TestCase):
    """"You" in the short document: your confirmed projects, at most 100 of a VM, and no name of anyone else (FR-011,
    INV-2, NFR-1)."""

    def test_a_101st_project_goes_into_the_rest_and_an_inferred_grant_names_none(self):
        site = StatsSite(self)
        lines, index = [], 0
        for number in range(101):
            for _ in range(1 if number == 100 else 2):
                lines.append(with_outcome(grant_line(GID % index, project="p%03d" % number), "GREEN"))
                index += 1
        for _ in range(3):
            lines.append(grant_line(GID % index, owner="alice/claude=a", project="inferred-only"))
            index += 1
        short = build(site, lines)
        self.assertEqual([item["project"] for item in short["projects"]["items"]], ["p%03d" % n for n in range(100)])
        self.assertEqual({item["grants"] for item in short["projects"]["items"]}, {2})
        self.assertEqual((short["projects"]["rest"], short["projects"]["truncated"]), (1, True))
        self.assertEqual((short["mine"]["confirmed"], short["mine"]["inferred"]), (201, 3))
        self.assertNotIn(b"inferred-only", short_bytes(short))

    def test_the_short_document_names_no_other_owner_or_project(self):
        site = StatsSite(self)
        lines = [with_outcome(grant_line(GID % 1, project="demo", repository="demo-repo"), "GREEN"),
                 with_outcome(grant_line(GID % 2, owner="bob", project="secret-proj", repository="secret-repo"),
                              "FAILED", base="bob"),
                 grant_line(GID % 3, owner="alice/ci", project="ci-proj", repository="ci-repo"),
                 grant_line(GID % 4, owner="alice/codex=x", project="x")]
        short = build(site, lines)
        raw = short_bytes(short)
        self.assertEqual(short["ended"], 4)
        self.assertIn(b'"demo"', raw)
        self.assertEqual(short["repositories"]["items"], [{"repository": "demo-repo", "grants": 1}])
        for name in (b"bob", b"secret-proj", b"secret-repo", b"alice/ci", b"ci-proj", b"ci-repo", b'"x"', b"codex",
                     GID.encode() % 2):
            self.assertNotIn(name, raw)
        self.assertNotIn("grants", short)

    def test_the_short_document_names_the_20_repositories_with_the_most_grants_and_sums_the_rest(self):
        site = StatsSite(self)
        names = ["r%02d" % n for n in range(21)]  # "r20" sorts last but has the most grants
        lines = [with_outcome(grant_line(GID % n, repository=name), "GREEN") for n, name in enumerate(names)]
        lines += [with_outcome(grant_line(GID % (100 + n), repository="r20"), "GREEN") for n in range(2)]
        document = json.loads(short_bytes(build(site, lines)))
        self.assertEqual([(item["repository"], item["grants"]) for item in document["repositories"]["items"]],
                         [("r20", 3)] + [("r%02d" % n, 1) for n in range(19)])
        self.assertEqual((document["repositories"]["rest"], document["repositories"]["truncated"]), (1, True))

    def test_100_projects_of_128_and_repositories_of_256_ascii_characters_fit_64_kib_and_wide_names_come_whole(self):
        for letter in ("a", '"', "\U0001F600"):  # plain, written as two characters each, wide
            with self.subTest(letter=letter):
                site = StatsSite(self)
                names = ["%03d" % n + letter * 125 for n in range(100)]
                repositories = ["%03d" % n + letter * 253 for n in range(100)]
                lines = [with_outcome(grant_line(GID % n, project=name, repository=repository), "GREEN")
                         for n, (name, repository) in enumerate(zip(names, repositories))]
                raw = short_bytes(build(site, lines))
                if letter.isascii():
                    self.assertLessEqual(len(raw), 65536)
                else:
                    self.assertGreater(len(raw), 65536)
                document = json.loads(raw)
                self.assertEqual(sorted(item["project"] for item in document["projects"]["items"]), names)
                self.assertEqual([item["repository"] for item in document["repositories"]["items"]],
                                 repositories[:stats.REPOSITORY_LIMIT])
                self.assertEqual((document["repositories"]["rest"], document["repositories"]["truncated"]),
                                 (100 - stats.REPOSITORY_LIMIT, True))


class FullDocumentTest(unittest.TestCase):
    """One VM's full document keeps every counter apart (FR-007, FR-005, FR-008)."""

    def test_each_counter_of_the_full_document_is_its_own(self):
        site = StatsSite(self)
        plan = [  # project, kind, started, verdict (None: no outcome), grants
            ("p1", "unit", True, "GREEN", 1), ("p1", "unit", True, "FAILED", 2),
            ("p1", "e2e", False, "INFRASTRUCTURE FAILURE", 3), ("p1", "e2e", True, None, 4),
            ("p2", "unit", False, None, 5), ("p2", "e2e", True, "TIMEOUT", 6), ("p2", "unit", True, "GREEN", 7)]
        lines, index = [], 0
        for project, kind, started, verdict, count in plan:
            for _ in range(count):
                # two projects of one repository: its rows add up both
                line = grant_line(GID % index, project=project, run_kind=kind, started=started, repository="r-a")
                if verdict is not None:
                    with_outcome(line, verdict, waited=4321 if index == 0 else 7)
                lines.append(line)
                index += 1
        lines.append(grant_line(GID % 100, project="p3", run_kind="lint", started=False, end="expired:activation"))
        lines += [grant_line(GID % (101 + n), project="p4", run_kind="bench", end="expired:lease", repository="r-b")
                  for n in range(2)]
        lines.append(grant_line(GID % 110, project="p5", run_kind="unit", broker_refusals=1))
        lines.append(grant_line(GID % 111, project="p5", run_kind="unit", broker_refusals=3,
                                broker_refusals_incomplete=True))
        for kind, count in (("transient_shortage", 2), ("exceeds_static_cap", 3), ("measurement_boundary", 5),
                            ("draining", 7)):
            lines += [dict(refusal_line("2027-01-10T00:00:00Z"), refusal=kind) for _ in range(count)]
        full = build(site, lines, full=True)
        self.assertEqual(cells(full["verdicts_by_project"], "project"), {
            "p1": {"started": ({"green": 1, "failed": 2}, {}, 4), "not_started": ({"infra": 3}, {}, 0)},
            "p2": {"started": ({"timeout": 6, "green": 7}, {}, 0), "not_started": ({}, {}, 5)},
            "p3": {"started": ({}, {}, 0), "not_started": ({}, {}, 1)},
            "p4": {"started": ({}, {}, 2), "not_started": ({}, {}, 0)},
            "p5": {"started": ({}, {}, 2), "not_started": ({}, {}, 0)}})
        self.assertEqual(cells(full["verdicts_by_repository"], "repository"), {
            "r-a": {"started": ({"green": 8, "failed": 2, "timeout": 6}, {}, 4),
                    "not_started": ({"infra": 3}, {}, 5)},
            "r-b": {"started": ({}, {}, 2), "not_started": ({}, {}, 0)},
            None: {"started": ({}, {}, 2), "not_started": ({}, {}, 1)}})
        self.assertEqual(full["expired_by_repository"], [{"repository": "r-b", "activation": 0, "lease": 2},
                                                         {"repository": None, "activation": 1, "lease": 0}])
        self.assertEqual(cells(full["verdicts_by_kind"], "run_kind"), {
            "unit": {"started": ({"green": 8, "failed": 2}, {}, 2), "not_started": ({}, {}, 5)},
            "e2e": {"started": ({"timeout": 6}, {}, 4), "not_started": ({"infra": 3}, {}, 0)},
            "lint": {"started": ({}, {}, 0), "not_started": ({}, {}, 1)},
            "bench": {"started": ({}, {}, 2), "not_started": ({}, {}, 0)}})
        self.assertEqual(full["expired_by_project"], [{"project": "p3", "activation": 1, "lease": 0},
                                                      {"project": "p4", "activation": 0, "lease": 2}])
        self.assertEqual(full["expired_by_kind"], [{"run_kind": "bench", "activation": 0, "lease": 2},
                                                   {"run_kind": "lint", "activation": 1, "lease": 0}])
        self.assertEqual(full["refusals"], [{"refusal": "draining", "count": 7},
                                            {"refusal": "exceeds_static_cap", "count": 3},
                                            {"refusal": "measurement_boundary", "count": 5},
                                            {"refusal": "transient_shortage", "count": 2}])
        self.assertEqual(full["broker_refusals"], {"count": 4, "incomplete": True})
        self.assertEqual((full["wait"]["n"], full["wait"]["max"]), (19, 4321))
        self.assertEqual((full["expired"], full["ended"]), ({"activation": 1, "lease": 2}, 33))


# ---- the command ----------------------------------------------------------------------

class CommandTest(unittest.TestCase):
    """`stats` through the command line: `state_corrupt`, no lock held, the full answer after gc (protocol §3)."""

    def test_an_unreadable_record_is_state_corrupt_and_status_and_acquire_answer_as_before(self):
        site = StatsSite(self)
        grant = site.grant()
        store.grant_path(site.root, grant["grant_id"]).write_text("{broken")
        code, document, _ = site.call("stats")
        self.assertEqual((code, document["error"]["code"]), (12, "state_corrupt"))
        self.assertEqual(document["error"]["details"]["grant_id"], grant["grant_id"])
        code, document, _ = site.call("status", "--owner", "alice")
        self.assertEqual((code, document["error"]["code"]), (12, "state_corrupt"))
        code, document = site.acquire(key="another")
        self.assertEqual((code, document["error"]["code"]), (12, "state_corrupt"))

    def test_stats_takes_no_state_cleanup_or_grant_lock(self):
        site = StatsSite(self)
        site.spawned = []
        grant = site.grant()
        gid = grant["grant_id"]
        held = []
        for path in (store.state_dir(site.root) / "lock", store.grants_dir(site.root) / (gid + ".cleanup"),
                     store.grants_dir(site.root) / (gid + ".lock")):
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
            self.addCleanup(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            held.append(fd)
        results = {}
        worker = threading.Thread(target=lambda: results.update(stats=site.call("stats", "--full")), daemon=True)
        worker.start()
        worker.join(30)
        self.assertFalse(worker.is_alive(), "stats waits for a lock")
        self.assertEqual(site.ok(results["stats"])["live"], 1)
        for fd in held:  # let go: an acquire beside stats must find every lock free of stats
            fcntl.flock(fd, fcntl.LOCK_UN)
        ctx = site.ctx()

        def sampler(ctx):  # stats is between its records and its history: an acquire beside it
            neighbour = threading.Thread(target=lambda: results.update(acquire=site.acquire(key="beside")),
                                         daemon=True)
            neighbour.start()
            neighbour.join(30)
            self.assertFalse(neighbour.is_alive(), "acquire waits for stats")
            return site.sample

        ctx.capacity_sampler = sampler
        stats.build(ctx, ctx.now() - DAY, None, False)
        code, document = results["acquire"]
        self.assertEqual(code, 0, document)

    def test_the_full_answer_after_the_record_is_gone_shows_the_latest_cleanup_oom_and_verdict(self):
        site = StatsSite(self)
        site.spawned = []
        grant = site.grant()
        gid = grant["grant_id"]
        site.ok(site.start(grant))
        fixture = site.docker.add_container(store.name_prefix(gid) + "fixture",
                                            {"progon.grant": gid, "progon.owner": "alice"}, status="exited")
        real_remove, left = site.docker.remove_container, [1]

        def remove(ref):
            if ref == fixture and left[0]:
                left[0] -= 1
                return
            real_remove(ref)

        site.docker.remove_container = remove
        site.clock.advance(10_000)  # past the lease: expired, its cleanup left pending
        site.call("wait", *site.cred(grant), "--seconds", "0")
        self.assertTrue(site.stored(grant)["cleanup_pending"])
        site.docker.containers[fixture]["State"]["OOMKilled"] = True
        site.ok(site.call("gc"))  # the cleanup again: done, and the OOM found
        site.ok(site.call("report", *site.cred(grant), "--verdict", "TIMEOUT", "--waited-seconds", "42",
                          "--base", "alice"))
        site.clock.advance(8 * DAY)  # past retention_days
        swept = site.ok(site.call("gc"))
        self.assertIn({"grant_id": gid, "action": "deleted"}, swept["removed"])
        self.assertIsNone(site.stored(grant))
        full = site.ok(site.call("stats", "--since", "2027-01-01T00:00:00Z", "--base", "alice", "--full"))
        [record] = full["grants"]
        self.assertEqual((record["grant_id"], record["cleanup_pending"], record["oom"], record["end"]),
                         (gid, False, True, "expired:lease"))
        self.assertEqual((record["outcome"]["verdict"], record["outcome"]["waited_seconds"]), ("TIMEOUT", 42))
        self.assertEqual((full["verdicts"]["timeout"], full["expired"]["lease"], full["oom"]), (1, 1, 1))


# ---- the week (`stats --week`) ----------------------------------------------------------------------

WEEK_KEYS = {"now", "capacity_cpu", "days", "top"}
FULL_COVERAGE = {"state": "full", "reasons": []}


def week(site, day):
    """The `week` of `stats --week day` through the command line."""
    return site.ok(site.call("stats", "--week", day))["week"]


def day_of(document, day):
    [entry] = [entry for entry in document["days"] if entry["day"] == day]
    return entry


class WeekArgumentsTest(unittest.TestCase):
    """`--week D` alone, a real day; the answer is the week and nothing else (protocol §3 `stats --week`)."""

    def test_week_dates_at_the_calendar_limits(self):
        site = StatsSite(self)
        first = week(site, "0001-01-01")["days"][0]
        self.assertEqual((first["day"], first["since"]), ("0001-01-01", "0001-01-01T00:00:00Z"))
        last = week(site, "9999-12-24")["days"][-1]
        self.assertEqual((last["day"], last["since"]), ("9999-12-31", "9999-12-31T00:00:00Z"))
        code, document, _ = site.call("stats", "--week", "9999-12-25")
        self.assertEqual((code, document["error"]["code"], document["error"]["details"].get("field")),
                         (2, "invalid_arguments", "week"))

    def test_a_day_that_is_not_one_or_other_arguments_beside_it_are_refused(self):
        site = StatsSite(self)
        for arguments in (["--week", "2026-02-30"], ["--week", "2026-1-5"], ["--week", ""], ["--week", "2026-01-05x"],
                          ["--week", "2027-01-08", "--since", "2027-01-01T00:00:00Z"],
                          ["--week", "2027-01-08", "--base", "alice"], ["--week", "2027-01-08", "--full"]):
            with self.subTest(arguments=arguments):
                code, document, _ = site.call("stats", *arguments)
                self.assertEqual((code, document["error"]["code"], document["error"]["details"]["field"]),
                                 (2, "invalid_arguments", "week"))
                self.assertIsInstance(document["error"]["message"], str)
                self.assertTrue(document["error"]["message"])

    def test_the_answer_is_the_week_alone_and_the_feature_is_named(self):
        site = StatsSite(self)
        site.spawned = []
        site.grant()
        code, document, _ = site.call("stats", "--week", "2027-01-08")
        self.assertEqual(code, 0, document)
        self.assertEqual(set(document), {"ok", "format", "week"})
        self.assertEqual((document["format"], set(document["week"])), (1, WEEK_KEYS))
        self.assertEqual(set(document["week"]["top"]), {"since", "until", "projects", "coverage"})
        self.assertEqual({key for entry in document["week"]["days"] for key in entry},
                         {"day", "since", "until", "cpu_hours", "wait", "coverage"})
        for features in (site.ok(site.call("hello"))["features"], site.ok(site.call("status", "--owner", "x"))["features"],
                         site.grant(key="another")["features"]):
            self.assertIn("stats_week", features)


class WeekCpuHoursTest(unittest.TestCase):
    """The CPU·h of a day and of the 7 × 24 h window: every owner's grants, with or without an outcome, over their
    holding cut by the window; a live grant to the server's now (US-5, the example of the spec)."""

    def test_top_reports_unrounded_cpu_seconds_even_when_hours_round_to_zero(self):
        site = StatsSite(self)
        site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        site.write_month("2027-01", [
            grant_line(GID % 1, project="long", cpu=1, acquired_at="2027-01-12T00:00:00Z",
                       ended_at="2027-01-12T01:00:02Z"),
            grant_line(GID % 2, project="tiny", cpu=0.001, acquired_at="2027-01-12T01:00:02Z",
                       ended_at="2027-01-12T01:00:03Z"),
        ])
        rows = week(site, "2027-01-08")["top"]["projects"]
        self.assertEqual([(row["project"], row.get("cpu_seconds"), row["cpu_hours"]) for row in rows],
                         [("long", "3602", 1.000556), ("tiny", "1/1000", 0.0)])

    def test_the_days_and_the_top_window_of_the_example(self):
        zone = os.environ.get("TZ")  # the days are UTC days whatever the process's zone
        self.addCleanup(time.tzset)
        self.addCleanup(lambda: os.environ.__setitem__("TZ", zone) if zone is not None
                        else os.environ.pop("TZ", None))
        os.environ["TZ"] = "Asia/Tokyo"
        time.tzset()
        site = StatsSite(self)
        site.spawned = []
        site.meta("2026-11-01T00:00:00Z", ["2026-12"])
        site.write_month("2026-12", [
            # 08.12 10:00-11:00: in the row of 08.12, not in the top window from 08.12 12:07
            with_outcome(grant_line(GID % 1, cpu=2, acquired_at="2026-12-08T10:00:00Z",
                                    ended_at="2026-12-08T11:00:00Z"), "GREEN", at_text="2026-12-08T11:00:00Z"),
            # another owner, no outcome, across midnight: one hour on each day
            grant_line(GID % 2, owner="bob", project="other", cpu=3, acquired_at="2026-12-10T23:00:00Z",
                       ended_at="2026-12-11T01:00:00Z"),
            with_outcome(grant_line(GID % 3, cpu=1, acquired_at="2026-12-12T06:00:00Z",
                                    ended_at="2026-12-12T08:00:00Z"), "FAILED", at_text="2026-12-12T08:00:00Z"),
        ])
        site.clock.now = at("2026-12-15T10:07:00Z")
        site.grant(cpu="4")  # live: held to the server's now
        site.clock.now = at("2026-12-15T12:07:00Z")
        document = week(site, "2026-12-08")
        self.assertEqual(document["now"], "2026-12-15T12:07:00Z")
        self.assertEqual([(entry["day"], entry["since"], entry["until"], entry["cpu_hours"], entry["coverage"])
                          for entry in document["days"]], [
            ("2026-12-08", "2026-12-08T00:00:00Z", "2026-12-09T00:00:00Z", 2.0, FULL_COVERAGE),
            ("2026-12-09", "2026-12-09T00:00:00Z", "2026-12-10T00:00:00Z", 0.0, FULL_COVERAGE),
            ("2026-12-10", "2026-12-10T00:00:00Z", "2026-12-11T00:00:00Z", 3.0, FULL_COVERAGE),
            ("2026-12-11", "2026-12-11T00:00:00Z", "2026-12-12T00:00:00Z", 3.0, FULL_COVERAGE),
            ("2026-12-12", "2026-12-12T00:00:00Z", "2026-12-13T00:00:00Z", 2.0, FULL_COVERAGE),
            ("2026-12-13", "2026-12-13T00:00:00Z", "2026-12-14T00:00:00Z", 0.0, FULL_COVERAGE),
            ("2026-12-14", "2026-12-14T00:00:00Z", "2026-12-15T00:00:00Z", 0.0, FULL_COVERAGE),
            ("2026-12-15", "2026-12-15T00:00:00Z", "2026-12-15T12:07:00Z", 8.0, FULL_COVERAGE)])
        self.assertEqual(document["top"], {
            "since": "2026-12-08T12:07:00Z", "until": "2026-12-15T12:07:00Z",
            "projects": [{"project": "demo", "cpu_hours": 10.0, "cpu_seconds": "36000"},
                         {"project": "other", "cpu_hours": 6.0, "cpu_seconds": "21600"}],
            "coverage": FULL_COVERAGE})

    def test_the_top_window_ranks_by_cpu_hours_then_name_and_leaves_out_what_held_nothing_in_it(self):
        site = StatsSite(self)  # now 2027-01-15T08:00Z: the top window starts at 2027-01-08T08:00Z
        site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        site.write_month("2027-01", [
            grant_line(GID % 1, project="early", cpu=1, acquired_at="2027-01-06T00:00:00Z",
                       ended_at="2027-01-06T01:00:00Z"),  # before the window: in its day, not in the top
            grant_line(GID % 2, project="zeta", cpu=1, acquired_at="2027-01-09T00:00:00Z",
                       ended_at="2027-01-09T01:00:00Z"),
            grant_line(GID % 3, project="alpha", cpu=1, acquired_at="2027-01-09T02:00:00Z",
                       ended_at="2027-01-09T03:00:00Z"),
            grant_line(GID % 4, project="omega", cpu=2, acquired_at="2027-01-12T04:00:00Z",
                       ended_at="2027-01-12T05:00:00Z"),
            grant_line(GID % 5, project="tiny", cpu=1, acquired_at="2027-01-12T06:00:00Z",
                       ended_at="2027-01-12T06:00:01Z"),  # one second: 1/3600 CPU·h, to 6 decimals
            grant_line(GID % 6, project="zero", cpu=0, acquired_at="2027-01-12T06:00:00Z",
                       ended_at="2027-01-12T06:00:01Z"),
        ])
        ranked = [{"project": "omega", "cpu_hours": 2.0, "cpu_seconds": "7200"},
                  {"project": "alpha", "cpu_hours": 1.0, "cpu_seconds": "3600"},
                  {"project": "zeta", "cpu_hours": 1.0, "cpu_seconds": "3600"},
                  {"project": "tiny", "cpu_hours": 0.000278, "cpu_seconds": "1"}]
        document = week(site, "2027-01-05")
        self.assertEqual(document["top"]["projects"], ranked)
        self.assertEqual(day_of(document, "2027-01-06")["cpu_hours"], 1.0)
        self.assertEqual(day_of(document, "2027-01-12")["cpu_hours"], 2.000278)
        # a week whose first day is after the window's start: the top window is the same 7 × 24 h before now
        self.assertEqual(week(site, "2027-01-10")["top"]["projects"], ranked)


class WeekHoldingTest(unittest.TestCase):
    def test_an_expired_grant_holds_until_its_cleanup_before_it_after_it_and_after_its_record_is_gone(self):
        """A grant past its activation deadline at 22:00, its cleanup at 22:00: the CPU·h of its day are the same
        before the pass, after it and after the record is deleted, on the moment of 22:00."""
        site = StatsSite(self)
        site.spawned = []
        site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        site.write_month("2027-01", [])
        site.clock.now = at("2027-01-10T20:00:00Z")
        grant = site.grant(cpu="2")
        site.clock.now = at("2027-01-10T22:00:00Z")  # past the activation deadline: overdue, not yet expired
        self.assertEqual(site.stored(grant)["state"], "offered")
        before = day_of(week(site, "2027-01-04"), "2027-01-10")["cpu_hours"]
        site.ok(site.call("gc"))  # expires and cleans it at 22:00
        self.assertEqual(site.stored(grant)["state"], "expired")
        after = day_of(week(site, "2027-01-04"), "2027-01-10")["cpu_hours"]
        site.clock.now = at("2027-01-18T22:00:00Z")  # past retention_days
        site.ok(site.call("gc"))
        self.assertIsNone(site.stored(grant))
        gone = day_of(week(site, "2027-01-04"), "2027-01-10")["cpu_hours"]
        self.assertEqual((before, after, gone), (4.0, 4.0, 4.0))


EMPTY_WAIT = {"n": 0, "max": None, "exact": [], "geometric": [], "exact_limit": 20, "alpha": 0.05}


class WeekWholeSecondTest(unittest.TestCase):
    def test_a_fractional_clock_counts_on_the_whole_second_it_writes_before_and_after_the_cleanup(self):
        """Clock 12:00:00.5: the answer's `now` and the day's end are 12:00:00, a live grant from 11:00 (1 CPU) holds
        1 CPU·h to it before its cleanup and after it, and a grant that ended at 12:00:00 (0.5 CPU·h from 11:30) has
        its outcome outside the day, whose window ends there."""
        site = StatsSite(self)
        site.spawned = []
        site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        site.write_month("2027-01", [
            with_outcome(grant_line(GID % 1, project="other", cpu=1, acquired_at="2027-01-10T11:30:00Z",
                                    ended_at="2027-01-10T12:00:00Z"), "GREEN", waited=7,
                         at_text="2027-01-10T12:00:00Z")])
        site.clock.now = at("2027-01-10T11:00:00Z")
        grant = site.grant(cpu="1")
        site.clock.now = at("2027-01-10T12:00:00Z") + 0.5  # past the activation deadline, not yet cleaned
        expected = {"day": "2027-01-10", "since": "2027-01-10T00:00:00Z", "until": "2027-01-10T12:00:00Z",
                    "cpu_hours": 1.5, "wait": EMPTY_WAIT, "coverage": FULL_COVERAGE}
        before = week(site, "2027-01-04")
        self.assertEqual((before["now"], day_of(before, "2027-01-10")), ("2027-01-10T12:00:00Z", expected))
        site.ok(site.call("gc"))  # the cleanup at the same clock
        self.assertEqual(site.stored(grant)["state"], "expired")
        after = week(site, "2027-01-04")
        self.assertEqual((after["now"], day_of(after, "2027-01-10")), ("2027-01-10T12:00:00Z", expected))
        self.assertEqual(before["top"], after["top"])
        self.assertEqual(after["top"]["until"], "2027-01-10T12:00:00Z")


class WeekWaitTest(unittest.TestCase):
    def test_the_wait_of_a_day_its_empty_day_and_its_unknown_day(self):
        site = StatsSite(self)  # now 2027-01-15T08:00Z
        site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        site.write_month("2027-01", [
            with_outcome(grant_line(GID % 1, acquired_at="2027-01-10T09:00:00Z", ended_at="2027-01-10T10:00:00Z"),
                         "GREEN", waited=99, at_text="2027-01-10T10:00:00Z"),
            with_outcome(grant_line(GID % 2, acquired_at="2027-01-11T09:00:00Z", ended_at="2027-01-11T10:00:00Z"),
                         "GREEN", waited=5, at_text="2027-01-11T10:00:00Z"),
            with_outcome(grant_line(GID % 3, acquired_at="2027-01-11T11:00:00Z", ended_at="2027-01-11T12:00:00Z"),
                         "FAILED", waited=30, at_text="2027-01-11T12:00:00Z"),
            grant_line(GID % 4, acquired_at="2027-01-11T13:00:00Z", ended_at="2027-01-11T14:00:00Z"),  # no outcome
            grant_line(GID % 5, acquired_at="2027-01-13T13:00:00Z", ended_at="2027-01-13T14:00:00Z"),  # no outcome
        ])
        document = week(site, "2027-01-10")
        # protocol §3: whole seconds up to 20 exactly, above them bucket k holds (20·1.05^(k−1), 20·1.05^k]:
        # 99 s in k = 33 (95.30, 100.06], 30 s in k = 9 (29.55, 31.03]
        self.assertEqual(day_of(document, "2027-01-10")["wait"],
                         {"n": 1, "max": 99, "exact": [], "geometric": [[33, 1]], "exact_limit": 20, "alpha": 0.05})
        self.assertEqual(day_of(document, "2027-01-11")["wait"],
                         {"n": 2, "max": 30, "exact": [[5, 1]], "geometric": [[9, 1]], "exact_limit": 20,
                          "alpha": 0.05})
        self.assertEqual(day_of(document, "2027-01-11")["cpu_hours"], 6.0)  # the one without an outcome counts too
        empty = day_of(document, "2027-01-12")  # no grant at all
        self.assertEqual((empty["cpu_hours"], empty["wait"], empty["coverage"]), (0, EMPTY_WAIT, FULL_COVERAGE))
        quiet = day_of(document, "2027-01-13")  # a grant without an outcome: no value waited
        self.assertEqual((quiet["cpu_hours"], quiet["wait"]), (2.0, EMPTY_WAIT))
        unknown = day_of(document, "2027-01-16")
        self.assertEqual((unknown["cpu_hours"], unknown["wait"], unknown["coverage"]["state"]), (None, None, "none"))


class WeekCoverageTest(unittest.TestCase):
    """The coverage of each window of the week (now 2027-01-15T08:00Z, retention_days 7, history_months 6)."""

    def states(self, document):
        return ({entry["day"]: (entry["coverage"]["state"], entry["coverage"]["reasons"])
                 for entry in document["days"]},
                (document["top"]["coverage"]["state"], document["top"]["coverage"]["reasons"]))

    def test_a_window_of_one_second_touches_the_new_utc_month(self):
        zone = os.environ.get("TZ")
        self.addCleanup(time.tzset)
        self.addCleanup(lambda: os.environ.pop("TZ", None) if zone is None else os.environ.__setitem__("TZ", zone))
        os.environ["TZ"] = "America/Los_Angeles"
        time.tzset()
        site = StatsSite(self)
        site.meta("2026-12-01T00:00:00Z", ["2026-12", "2027-01"])
        site.write_month("2026-12", [])
        site.clock.now = at("2027-01-01T00:00:01Z")
        document = week(site, "2026-12-25")
        self.assertEqual(day_of(document, "2026-12-31")["coverage"], FULL_COVERAGE)
        self.assertEqual(day_of(document, "2027-01-01")["coverage"],
                         {"state": "partial", "reasons": ["history_month_missing"]})

    def test_missing_history_is_unknown_when_the_window_ends_at_record_retention(self):
        site = StatsSite(self)
        site.meta("2026-12-01T00:00:00Z", ["2026-12", "2027-01"])
        site.write_month("2027-01", [])
        site.clock.now = at("2027-01-08T00:00:00Z")
        entry = day_of(week(site, "2026-12-31"), "2026-12-31")
        self.assertEqual((entry["coverage"]["state"], entry["cpu_hours"], entry["wait"]), ("none", None, None))

    def test_missing_history_leaves_a_day_unknown_without_retained_records(self):
        site = StatsSite(self)
        site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        document = week(site, "2027-01-07")
        uncovered = day_of(document, "2027-01-07")
        retained = day_of(document, "2027-01-08")
        self.assertEqual((uncovered["coverage"]["state"], uncovered["cpu_hours"], uncovered["wait"]),
                         ("none", None, None))
        self.assertEqual((retained["coverage"]["state"], retained["cpu_hours"], retained["wait"]),
                         ("partial", 0.0, EMPTY_WAIT))

        site.spawned = []  # leave the missing history file and the retained grant as they are
        site.clock.now = at("2027-01-07T23:00:00Z")
        site.grant(cpu="2")
        site.clock.now = at("2027-01-15T08:00:00Z")
        surviving = day_of(week(site, "2027-01-07"), "2027-01-07")
        self.assertEqual((surviving["coverage"]["state"], surviving["cpu_hours"]), ("partial", 2.0))

    def test_each_reason_on_the_windows_it_touches(self):
        full = ("full", [])
        site = StatsSite(self)  # no history: the records cover from now - 7 days, 2027-01-08T08:00Z
        days, top = self.states(week(site, "2027-01-05"))
        self.assertEqual(days, {"2027-01-05": ("none", ["before_data"]), "2027-01-06": ("none", ["before_data"]),
                                "2027-01-07": ("none", ["before_data"]), "2027-01-08": ("partial", ["before_data"]),
                                "2027-01-09": full, "2027-01-10": full, "2027-01-11": full, "2027-01-12": full})
        self.assertEqual(top, full)
        unknown = day_of(week(site, "2027-01-05"), "2027-01-06")
        self.assertEqual((unknown["cpu_hours"], unknown["wait"]), (None, None))

        late = StatsSite(self)  # the days after now
        days, _ = self.states(week(late, "2027-01-10"))
        self.assertEqual((days["2027-01-15"], days["2027-01-16"], days["2027-01-17"]),
                         (full, ("none", ["after_now"]), ("none", ["after_now"])))

        for reason in ("missing", "unreadable"):
            with self.subTest(month=reason):
                site = StatsSite(self)
                site.meta("2026-12-01T00:00:00Z", ["2026-12", "2027-01"])
                site.write_month("2027-01", [])
                if reason == "unreadable":
                    site.write_month("2026-12", [])
                    path = str(history.month_path(site.root, "2026-12"))
                    with failing_open(lambda opened: opened == path, errno.EACCES):
                        days, top = self.states(stats.week(site.ctx(), at("2026-12-30T00:00:00Z")))
                else:
                    days, top = self.states(week(site, "2026-12-30"))
                marked = ("none", ["history_month_" + reason])
                self.assertEqual(days, {"2026-12-30": marked, "2026-12-31": marked, "2027-01-01": full,
                                        "2027-01-02": full, "2027-01-03": full, "2027-01-04": full,
                                        "2027-01-05": full, "2027-01-06": full})
                self.assertEqual(top, full)

        skipped = StatsSite(self)
        skipped.meta("2026-12-01T00:00:00Z", ["2026-12", "2027-01"])
        skipped.write_month("2026-12", [])
        skipped.write_month("2027-01", [], raw=b"{broken\n")
        days, top = self.states(week(skipped, "2026-12-30"))
        marked = ("partial", ["skipped_lines"])
        self.assertEqual(days, {day: marked for day in days})  # every window of the months read, December's too
        self.assertEqual(len(days), 8)
        self.assertEqual(top, marked)

        # a week across two months: a month's mark falls on its own days only
        october = ["2026-10-28", "2026-10-29", "2026-10-30", "2026-10-31"]
        november = ["2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04"]
        months = ["2026-10", "2026-11", "2026-12", "2027-01"]
        for left_out, marked_days, other_days in (("2026-11", november, october), ("2026-10", october, november)):
            with self.subTest(missing=left_out):
                site = StatsSite(self)
                site.meta("2026-10-01T00:00:00Z", months)
                for month in months:
                    if month != left_out:
                        site.write_month(month, [])
                days, _ = self.states(week(site, "2026-10-28"))
                self.assertEqual(days, dict({day: full for day in other_days},
                                            **{day: ("none", ["history_month_missing"]) for day in marked_days}))
        with self.subTest(skipped="2027-01"):
            site = StatsSite(self)
            site.meta("2026-10-01T00:00:00Z", months)
            for month in months:
                site.write_month(month, [], raw=b"{broken\n" if month == "2027-01" else b"")
            days, _ = self.states(week(site, "2026-10-28"))
            self.assertEqual(days, {day: ("partial", ["skipped_lines"]) for day in october + november})

        # history_months 6: the pass reads the history from 2026-07-01 on; June's days come from the records alone
        site = StatsSite(self, toml=SERVER_TOML.replace("retention_days = 7", "retention_days = 400"))
        site.meta("2026-12-01T00:00:00Z", ["2026-12", "2027-01"])
        site.write_month("2026-12", [])
        site.write_month("2027-01", [], raw=b"{broken\n")
        days, _ = self.states(week(site, "2026-06-28"))
        self.assertEqual(days, dict({day: full for day in ("2026-06-28", "2026-06-29", "2026-06-30")},
                                    **{"2026-07-0%d" % index: ("partial", ["skipped_lines"]) for index in range(1, 6)}))

        at_midnight = StatsSite(self)  # now is the start of a day: that day is after now, unknown
        at_midnight.clock.now = at("2027-01-15T00:00:00Z")
        today = day_of(week(at_midnight, "2027-01-08"), "2027-01-15")
        self.assertEqual((today["coverage"], today["cpu_hours"]), ({"state": "none", "reasons": ["after_now"]}, None))

        enabled = StatsSite(self)  # the history starts at 2027-01-07T00:00Z, before the records' 2027-01-08T08:00Z
        enabled.meta("2027-01-07T00:00:00Z", ["2027-01"])
        enabled.write_month("2027-01", [])
        before = day_of(week(enabled, "2027-01-05"), "2027-01-06")  # its window ends where the data start
        self.assertEqual((before["coverage"], before["cpu_hours"]),
                         ({"state": "none", "reasons": ["before_data"]}, None))


class WeekSizeTest(unittest.TestCase):
    def test_every_project_of_the_top_window_uncut_and_no_grant_in_the_answer(self):
        """1000 grants of 101 projects in the 7 × 24 h window, each 1 CPU for 1 h: project i has 10 grants for i < 91,
        9 above; the answer holds 8 days and 101 projects, ties by name, and no grant."""
        site = StatsSite(self)  # now 2027-01-15T08:00Z
        site.meta("2027-01-01T00:00:00Z", ["2027-01"])
        site.write_month("2027-01", [
            grant_line(GID % (index + 1), project="p%03d" % (index % 101), cpu=1, acquired_at="2027-01-12T00:00:00Z",
                       ended_at="2027-01-12T01:00:00Z") for index in range(1000)])
        code, document, raw = site.call("stats", "--week", "2027-01-08")
        self.assertEqual(code, 0, document)
        result = document["week"]
        expected = [{"project": "p%03d" % index, "cpu_hours": 10.0, "cpu_seconds": "36000"} for index in range(91)] \
            + [{"project": "p%03d" % index, "cpu_hours": 9.0, "cpu_seconds": "32400"} for index in range(91, 101)]
        self.assertEqual(result["top"]["projects"], expected)
        self.assertEqual(len(result["days"]), 8)
        self.assertEqual(day_of(result, "2027-01-12")["cpu_hours"], 1000.0)
        self.assertNotIn((GID % 1).encode(), raw)
        self.assertNotIn(b"grant_id", raw)
        self.assertEqual(result["capacity_cpu"],
                         admission.static_capacity(site.sample, config.load(site.root).reserve)["cpu"])
        self.assertEqual(result["capacity_cpu"], 14.0)  # 16 CPUs of the sample minus the reserve of 2


if __name__ == "__main__":
    unittest.main()
