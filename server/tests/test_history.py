"""The run history (protocol §2, "Run history"): appending, healing a torn line, the reader, the lock, durability,
retention of months, enabling the history, and the layout's modes."""

import errno
import json
import multiprocessing
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon_server import grants, history, store
from tests.support import (HistoryLockGuard, Site, failing_open, fd_path, force_remove, held_history_lock, make_tar)

MOMENT = store.epoch("2026-12-08T10:00:00Z")
MONTH = "2026-12"


def line(number, **fields):
    return dict({"v": 1, "kind": "grant", "grant_id": "%032x" % number}, **fields)


class HistoryRoot:
    """A root whose history is enabled, without a site around it."""

    def __init__(self, testcase):
        self.root = Path(tempfile.mkdtemp(prefix="progon-history-test-")).resolve()
        testcase.addCleanup(force_remove, self.root)
        history.enable(self.root, MOMENT)

    def append(self, document, moment=MOMENT):
        with history.writer(self.root, wait=True) as writer:
            return writer.append(document, moment)

    def read(self, month=MONTH):
        return history.read_file(history.month_path(self.root, month))

    def month_file(self, month=MONTH):
        return history.month_path(self.root, month)


def writes_to_months(real_write, on_month_write):
    """An `os.write` double: writes to a month file go through `on_month_write(real_write, fd, data)`."""

    def write(fd, data):
        path = fd_path(fd) or ""
        if path.endswith(history.SUFFIX):
            return on_month_write(real_write, fd, data)
        return real_write(fd, data)

    return write


class AppendTest(unittest.TestCase):
    def test_append_refuses_a_symbolic_link_and_leaves_its_target_intact(self):
        site = HistoryRoot(self)
        target = site.root / "existing-history.txt"
        original = b"existing history\n"
        target.write_bytes(original)
        month = site.month_file()
        month.symlink_to(target)

        with self.assertRaises(history.HistoryUnavailable) as caught:
            site.append(line(1))

        self.assertEqual(caught.exception.code, "history_write_failed")
        self.assertTrue(month.is_symlink())
        self.assertEqual(target.read_bytes(), original)

    def test_short_writes_are_finished_and_a_torn_line_never_joins_the_next(self):
        site = HistoryRoot(self)
        real_write = os.write
        first, second, torn, fourth = line(1), line(2, owner="b" * 200), line(3, owner="c" * 200), line(4)
        site.append(first)

        # a short write: half of the bytes go out, the rest must follow
        def short(real, fd, data):
            data = bytes(data)
            return real(fd, data[:max(1, len(data) // 2)])

        with mock.patch("os.write", writes_to_months(real_write, short)):
            site.append(second)

        # a full disk in the middle of a line: part of it is on disk, the write fails
        def enospc(real, fd, data):
            data = bytes(data)
            real(fd, data[:len(data) // 3])
            raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch("os.write", writes_to_months(real_write, enospc)):
            with self.assertRaises(history.HistoryUnavailable) as caught:
                site.append(torn)
        self.assertEqual(caught.exception.code, "history_write_failed")
        site.append(fourth)

        lines, skipped = site.read()
        self.assertEqual(lines, [first, second, fourth])
        self.assertEqual(skipped, 1)


class ReaderTest(unittest.TestCase):
    def test_a_tail_without_its_newline_is_neither_read_nor_counted_until_a_line_follows_it(self):
        site = HistoryRoot(self)
        first, second = line(1), line(2)
        site.append(first)
        with open(site.month_file(), "ab") as handle:
            handle.write(b'{"v":1,"kind":"gra')
        self.assertEqual(site.read(), ([first], 0))
        with open(site.month_file(), "ab") as handle:
            handle.write(b"\n" + history.encode(second))
        self.assertEqual(site.read(), ([first, second], 1))

    def test_exactly_three_kinds_of_line_are_skipped_and_an_unknown_field_is_read(self):
        site = HistoryRoot(self)
        first, extra = line(1), line(2, future_field={"x": 1})
        with open(site.month_file(), "wb") as handle:
            handle.write(history.encode(first))
            handle.write(b'{"v":1,"kind":"grant","grant_id":"00\n')  # torn in the middle of the file
            handle.write(history.encode(line(3, v=2)))  # a version this reader does not know
            handle.write(b"not json at all\n")  # unreadable JSON
            handle.write(history.encode(extra))
        lines, skipped = site.read()
        self.assertEqual(lines, [first, extra])
        self.assertEqual(skipped, 3)


class ParallelWritersTest(unittest.TestCase):
    def run_writer(self, target, *arguments):
        # Reuse the runner's loaded modules, including mutmut's instrumented history, in a separate process.
        process = multiprocessing.get_context("fork").Process(target=target, args=arguments)
        process.start()
        self.addCleanup(self.reap_writer, process)
        return process

    @staticmethod
    def reap_writer(process):
        if process.is_alive():
            process.kill()
        process.join()
        process.close()

    def wait_for_writer(self, process):
        process.join(timeout=120)
        self.assertIsNotNone(process.exitcode, "history writer did not finish")
        self.assertEqual(process.exitcode, 0)

    @staticmethod
    def write_lines(root, name, count):
        for index in range(count):
            document = {"v": 1, "kind": "grant", "grant_id": "%s-%d" % (name, index), "pad": name * 70000}
            with history.writer(root, wait=True) as writer:
                writer.append(document, MOMENT)

    @staticmethod
    def write_torn_line(root):
        def interrupt(real_write, fd, data):
            real_write(fd, bytes(data)[:len(data) // 2])
            os._exit(0)

        with mock.patch("os.write", writes_to_months(os.write, interrupt)):
            with history.writer(root, wait=True) as writer:
                writer.append({"v": 1, "kind": "grant", "grant_id": "a", "pad": "a" * 1000}, MOMENT)

    def test_writers_in_separate_processes_neither_mix_nor_tear_their_lines(self):
        site = HistoryRoot(self)
        processes = [self.run_writer(self.write_lines, site.root, name, 4) for name in "abc"]
        for process in processes:
            self.wait_for_writer(process)
        lines, skipped = site.read()
        self.assertEqual(skipped, 0)
        expected = {("%s-%d" % (name, index), name * 70000) for name in "abc" for index in range(4)}
        self.assertEqual(len(lines), 12)
        self.assertEqual({(found["grant_id"], found["pad"]) for found in lines}, expected)

    def test_a_writer_that_dies_in_the_middle_of_a_line_leaves_the_next_writer_a_whole_line(self):
        site = HistoryRoot(self)
        self.wait_for_writer(self.run_writer(self.write_torn_line, site.root))
        self.wait_for_writer(self.run_writer(self.write_lines, site.root, "b", 1))
        lines, skipped = site.read()
        self.assertEqual([(found["grant_id"], found["pad"]) for found in lines], [("b-0", "b" * 70000)])
        self.assertEqual(skipped, 1)


class LineSizeTest(unittest.TestCase):
    def test_ascii_fields_at_the_protocol_limits_fit_3_kib_and_multibyte_ones_are_written_whole(self):
        doubled = '"\\' * 64  # 128 characters JSON writes as two each
        ascii_line = line(1, owner=doubled, project=doubled, base=doubled, verdict=doubled[:64])
        self.assertLessEqual(len(history.encode(ascii_line)), 3072)

        site = HistoryRoot(self)
        wide = "\U0001F600" * 300  # beyond the protocol's limits: the history writes any line whole
        wide_line = line(2, owner=wide, project=wide, base=wide, verdict=wide[:64])
        site.append(wide_line)
        raw = site.month_file().read_bytes()
        self.assertGreater(len(raw), 2048)
        self.assertIn(wide.encode("utf-8"), raw)  # as UTF-8, not as \\u escapes
        self.assertEqual(site.read(), ([wide_line], 0))


class EnableTest(unittest.TestCase):
    def test_the_first_command_that_reads_the_config_enables_the_history_and_none_rewrites_it(self):
        site = Site(self)
        Site.ok(site.call("hello"))
        self.assertFalse(history.meta_path(site.root).exists())
        Site.ok(site.call("status", "--owner", "alice"))
        written = history.meta_path(site.root).read_bytes()
        self.assertEqual(json.loads(written), {"enabled_at": store.iso(site.clock()), "months": []})
        site.clock.advance(3600)
        Site.ok(site.call("status", "--owner", "alice"))
        self.assertEqual(history.meta_path(site.root).read_bytes(), written)
        Site.ok(site.call("gc"))  # registers the current month (decision 1)
        registered = history.meta_path(site.root).read_bytes()
        site.clock.advance(3600)
        Site.ok(site.call("status", "--owner", "alice"))  # a root with a registered month: nothing is rewritten
        self.assertEqual(history.meta_path(site.root).read_bytes(), registered)

    def test_gc_registers_the_current_month_and_keeps_the_time_of_enabling(self):
        site = Site(self)
        Site.ok(site.call("status", "--owner", "alice"))
        enabled_at = json.loads(history.meta_path(site.root).read_bytes())["enabled_at"]
        site.clock.advance(3600)
        Site.ok(site.call("gc"))
        self.assertEqual(json.loads(history.meta_path(site.root).read_bytes()),
                         {"enabled_at": enabled_at, "months": [history.month_of(site.clock())]})
        self.assertTrue(history.month_path(site.root, history.month_of(site.clock())).is_file())

    def test_a_meta_file_that_cannot_be_made_changes_no_answer_and_the_next_command_makes_it(self):
        control = Site(self)
        expected = control.call("status", "--owner", "alice")
        site = Site(self)
        with failing_open(lambda path: path.startswith(str(history.meta_path(site.root)) + ".tmp-")):
            answer = site.call("status", "--owner", "alice")
        self.assertEqual(answer, expected)
        self.assertFalse(history.meta_path(site.root).exists())
        Site.ok(site.call("status", "--owner", "alice"))
        self.assertEqual(json.loads(history.meta_path(site.root).read_bytes())["enabled_at"], store.iso(site.clock()))

    def test_a_held_history_lock_is_not_waited_for_and_changes_no_answer(self):
        control = Site(self)
        expected = control.call("status", "--owner", "alice")
        site = Site(self)
        guard = HistoryLockGuard(site.root)
        with held_history_lock(site.root):
            with guard.watching():
                answer = site.call("status", "--owner", "alice")
        self.assertEqual(guard.violations, [])
        self.assertEqual(guard.attempts, 1)
        self.assertEqual(answer, expected)
        self.assertFalse(history.meta_path(site.root).exists())
        Site.ok(site.call("status", "--owner", "alice"))
        self.assertTrue(history.meta_path(site.root).exists())


class RetentionTest(unittest.TestCase):
    def test_a_month_goes_when_the_retention_has_passed_for_its_last_moment(self):
        cases = [("2026-06", 6, "2026-12-31T23:59:59Z", False), ("2026-06", 6, "2027-01-01T00:00:00Z", True),
                 ("2026-08", 6, "2027-02-28T23:59:59Z", False), ("2026-08", 6, "2027-03-01T00:00:00Z", True),
                 ("2026-06", 2, "2026-08-31T23:59:59Z", False), ("2026-06", 2, "2026-09-01T00:00:00Z", True)]
        for month, months, moment, expired in cases:
            with self.subTest(month=month, months=months, moment=moment):
                self.assertEqual(history.month_expired(month, store.epoch(moment), months), expired)


class DurabilityTest(unittest.TestCase):
    def fsync_failing_on(self, target):
        real = os.fsync

        def fsync(fd):
            if fd_path(fd) == str(target):
                raise OSError(errno.EIO, "Input/output error")
            return real(fd)

        return mock.patch("os.fsync", fsync)

    def test_a_failed_fsync_of_a_month_file_or_of_the_directory_is_an_error(self):
        site = HistoryRoot(self)
        site.append(line(1))
        for target in (site.month_file(), history.history_dir(site.root)):
            with self.subTest(target=target.name):
                with self.fsync_failing_on(target):
                    with self.assertRaises(history.HistoryUnavailable) as caught:
                        history.make_durable(site.root, [MONTH])
                self.assertEqual(caught.exception.code, "history_fsync_failed")
        history.make_durable(site.root, [MONTH])


class RegistrationTest(unittest.TestCase):
    def test_a_month_is_registered_before_its_first_line_and_a_failed_registration_writes_none(self):
        site = HistoryRoot(self)
        meta = history.meta_path(site.root)
        with failing_open(lambda path: path.startswith(str(meta) + ".tmp-")):
            with self.assertRaises(history.HistoryUnavailable) as caught:
                site.append(line(1))
        self.assertEqual(caught.exception.code, "history_write_failed")
        self.assertFalse(site.month_file().exists())
        self.assertEqual(json.loads(meta.read_bytes())["months"], [])

        months_at_write = []
        real_write = os.write

        def watching(real, fd, data):
            months_at_write.append(json.loads(meta.read_bytes())["months"])
            return real(fd, data)

        with mock.patch("os.write", writes_to_months(real_write, watching)):
            site.append(line(2))
        self.assertTrue(months_at_write)
        self.assertTrue(all(MONTH in months for months in months_at_write))
        self.assertEqual(site.read(), ([line(2)], 0))


class LayoutTest(unittest.TestCase):
    def test_the_history_is_the_server_users_only(self):
        site = HistoryRoot(self)
        site.append(line(1))
        mode = lambda path: path.stat().st_mode & 0o777
        self.assertEqual(mode(history.history_dir(site.root)), 0o700)
        for path in (site.month_file(), history.meta_path(site.root), history.lock_path(site.root)):
            with self.subTest(path=path.name):
                self.assertEqual(mode(path), 0o600)


LINE_KEYS = {"v", "kind", "grant_id", "at", "fseq"}
# The facts of a `grant` line, as protocol §2 lists them.
PROTOCOL_FACTS = {"owner", "project", "run_kind", "cpu", "memory_mib", "disk_mib", "acquired_at", "started_at",
                  "finished_at", "ended_at", "started", "end", "exit_code", "oom", "oom_total", "cleanup_pending",
                  "broker_refusals", "broker_refusals_incomplete", "preparation_seconds", "repository"}


def terminal_record(text, kind_text):
    """A terminal grant record whose text fields are `text` and whose run kind is `kind_text`; every number at the
    protocol's bounds of a run."""
    return {"grant_id": "a" * 32, "owner": text, "project": text, "repository": text + text,
            "task": "progon %s %s" % (kind_text, "r" * 40),
            "cpu": 1024.5, "memory_mib": 4_194_304, "disk_mib": 16_777_216, "created_at": "2027-01-15T08:00:00Z",
            "started_at": "2027-01-15T08:01:00Z", "finished_at": "2027-01-15T09:01:00Z",
            "released_at": "2027-01-15T09:02:00Z", "state": "expired", "expired_reason": "lease",
            "exit_code": -2_147_483_648, "oom_killed": True, "oom_killed_total": 1_000_000_000,
            "oom_killed_ids": [], "cleanup_pending": True, "events": [], "events_dropped": True,
            "run_container": "c" * 64, "container_states": {}}


class GrantLineSizeTest(unittest.TestCase):
    def lines(self, root, text, kind_text):
        record = terminal_record(text, kind_text)
        facts = history.facts(root, record)
        facts["preparation_seconds"] = {"pull": 10 ** 9, "build": 10 ** 9, "commit": 10 ** 9, "load": 10 ** 9}
        moment = store.iso(MOMENT)
        grant = dict(facts, v=1, kind="grant", grant_id=record["grant_id"], at=moment, fseq=1)
        update = dict(facts, v=1, kind="update", grant_id=record["grant_id"], at=moment, fseq=10 ** 9)
        return grant, update

    def test_grant_and_update_lines_fit_3_kib_with_ascii_at_the_limits_and_are_whole_with_wide_characters(self):
        site = HistoryRoot(self)
        doubled = '"\\' * 64  # 128 characters JSON writes as two each
        narrow = self.lines(site.root, doubled, '"' * 64)
        # the largest: a grant line that carries an outcome reported before it, whose base is not the owner's
        outcome = dict({name: grants.COUNTER_LIMIT for name in grants.COUNTERS}, verdict=doubled[:64],
                       waited_seconds=grants.WAITED_LIMIT, base="\\" * 128, at=store.iso(MOMENT), oseq=10 ** 9)
        embedded = dict(narrow[0], outcome=history.outcome_fields(terminal_record(doubled, '"' * 64), outcome))
        for line in (*narrow, embedded):
            with self.subTest(kind=line["kind"], outcome="outcome" in line, text="ascii"):
                self.assertLessEqual(len(history.encode(line)), 3072)
        wide = "\U0001F600" * 128
        written = self.lines(site.root, wide, "\U0001F600" * 64)
        for line in written:
            site.append(line)
        raw = site.month_file().read_bytes()
        self.assertIn(wide.encode("utf-8"), raw)
        lines, skipped = site.read()
        self.assertEqual((lines, skipped), (list(written), 0))
        for wide_line, narrow_line in zip(written, narrow):
            self.assertGreater(len(history.encode(wide_line)), len(history.encode(narrow_line)))


class MetadataOnlyTest(unittest.TestCase):
    MARKER = "MARKER-7f3a9c"

    def test_the_history_holds_metadata_only_and_its_lines_keys_of_the_closed_list(self):
        site = Site(self)
        grant = site.grant(task="progon unit demo-unit-1", repository="https://git.example.org/demo.git")
        gid = grant["grant_id"]
        cred = site.cred(grant)
        site.ok(site.call("upload", *cred, stdin=make_tar([("notes.txt", "file", self.MARKER.encode())])))
        site.ok(site.call("secret", *cred, "--kind", "netrc", stdin=("machine %s\n" % self.MARKER).encode()))
        site.ok(site.start(grant, environment={"SECRET_MARKER": self.MARKER}))
        stored = site.stored(grant)
        site.docker.logs_data[stored["run_container"]] = ("test output %s\n" % self.MARKER).encode()
        workdir = Path(stored["workdir"])
        (workdir / "results").mkdir(exist_ok=True)
        (workdir / "results" / "out.txt").write_text(self.MARKER)
        stored["events"].append(store.make_event(site.clock(), "note", None, None, "event " + self.MARKER))
        store.write_grant(site.root, stored)
        site.ok(site.call("release", *cred))
        # a later fact of the ended grant (a cleanup left pending, an OOM it found): an `update` line
        stored = site.stored(grant)
        stored.update(cleanup_pending=True, oom_killed=True)
        stored["events"].append(store.make_event(site.clock(), "note", None, None, "later " + self.MARKER))
        store.write_grant(site.root, stored)
        site.ok(site.call("release", *cred))

        raw = b"".join(path.read_bytes() for path in sorted(history.history_dir(site.root).iterdir())
                       if path.is_file())
        for secret in (self.MARKER, grant["token"], str(workdir), str(site.root)):
            with self.subTest(found=secret[:16]):
                self.assertNotIn(secret.encode(), raw)
        lines = {}
        for path in sorted(history.history_dir(site.root).glob("*" + history.SUFFIX)):
            for line in history.read_file(path)[0]:
                if line["grant_id"] == gid:
                    lines.setdefault(line["kind"], []).append(line)
        self.assertEqual(sorted(lines), ["grant", "update"])
        self.assertEqual(set(lines["grant"][0]), PROTOCOL_FACTS | LINE_KEYS)
        self.assertEqual(set(lines["update"][0]), {"oom"} | LINE_KEYS)
        self.assertTrue(set(lines["update"][0]) <= PROTOCOL_FACTS | LINE_KEYS)


class RepositoryFactTest(unittest.TestCase):
    def grant_line(self, site, grant):
        site.ok(site.call("release", *site.cred(grant)))
        for path in sorted(history.history_dir(site.root).glob("*" + history.SUFFIX)):
            for line in history.read_file(path)[0]:
                if line["grant_id"] == grant["grant_id"] and line["kind"] == "grant":
                    return line
        self.fail("no grant line")

    def test_the_grant_line_carries_the_repository_acquire_took_and_a_grant_without_one_has_no_such_fact(self):
        site = Site(self)
        named = site.grant(key="named", repository="https://git.example.org/team/demo.git")
        unnamed = site.grant(key="unnamed")
        self.assertEqual(self.grant_line(site, named)["repository"], "https://git.example.org/team/demo.git")
        self.assertNotIn("repository", self.grant_line(site, unnamed))

    def test_a_grant_recorded_without_a_repository_gets_no_update_line_for_it(self):
        # a grant of an older server: its mark holds facts without the key, and nothing it has changed since
        site = Site(self)
        grant = site.grant()
        self.grant_line(site, grant)
        stored = site.stored(grant)
        stored["history_mark"]["facts"].pop("repository", None)  # as an older server wrote the mark
        store.write_grant(site.root, stored)
        site.ok(site.call("release", *site.cred(grant)))
        kinds = [line["kind"] for path in sorted(history.history_dir(site.root).glob("*" + history.SUFFIX))
                 for line in history.read_file(path)[0] if line["grant_id"] == grant["grant_id"]]
        self.assertEqual(kinds, ["grant"])


if __name__ == "__main__":
    unittest.main()
