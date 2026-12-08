"""`stats` (protocol §3): its sources read in order, a grant merged from them once, coverage, belonging to a base,
the window and the day of a grant by its end."""

import datetime
import errno
import json
import os
import time
import unittest

from progon_server import config, history, stats, store
from progon_server.errors import ProgonError

from support import Site, failing_open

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

        def sampler(ctx, records):  # after the records are read, before the history is
            seen.append([r["grant_id"] for r in records])
            site.docker.containers[fixture]["State"]["OOMKilled"] = True
            site.clock.advance(8 * DAY)  # past retention_days: gc deletes the record
            site.ok(site.call("report", *site.cred(grant), "--verdict", "FAILED", "--waited-seconds", "3",
                              "--base", "alice"))
            swept = site.ok(site.call("gc"))
            self.assertIn({"grant_id": gid, "action": "deleted"}, swept["removed"])
            self.assertIsNone(site.stored(grant))
            return site.sample

        ctx = site.ctx()
        now = ctx.now()
        ctx.sampler = sampler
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
        owner, project = "\U0001F600" * 128, "\U0001F601" * 128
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
    """What the history and the records cover of the window (ФТ-006, SC-011, SC-024). The clock: 2027-01-15T08:00Z;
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

        def sampler(ctx, records):
            os.unlink(history.month_path(self.site.root, "2026-12"))
            return self.site.sample

        ctx.sampler = sampler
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


class BelongingTest(unittest.TestCase):
    """«You»: the grants of the caller's base, confirmed by a client outcome or inferred from the owner (Р-6, ИНВ-3,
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


if __name__ == "__main__":
    unittest.main()
