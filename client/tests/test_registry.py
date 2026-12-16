"""The registry of accepted mutants (`progon.registry`): its format, what can be written over, and the write.

The write tests use a real git repository, real `flock` and real processes; without git they are skipped.
"""

import copy
import errno
import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import progon
from progon import acceptance, registry
from progon.registry import RegistryError

ROOT = str(Path(progon.__file__).resolve().parent.parent)


def child_env():
    """The environment of a child Python that imports from the same paths as this test, whatever the runner added:
    under mutmut the mutated `progon` imports `mutmut` from the user site, which `python -I` would not see."""
    return dict(os.environ, PYTHONPATH=os.pathsep.join(path for path in sys.path if path))


# A whole fingerprint as `acceptance.canonical` makes it, written out.
FINGERPRINT = {
    "format": 1, "kind": "mutation", "tool": "mutmut", "workdir": "", "file": "calc/core.py",
    "source": {"dest": "", "repo": "..", "name": "calc/core.py"},
    "place": {"format": 1, "scope": None, "mutator": "Boundary",
              "area": {"kind": "function", "digest": "sha256:" + "ab" * 32, "path": []},
              "position": {"line": 1, "start": 8, "end": 14}, "fragment": "v > hi", "gaps": [],
              "replacement": "v >= hi", "tree": "calc/core.py"},
}


def numbered_fingerprint(number):
    """FINGERPRINT of a mutant of its own: its position's line is `number`."""
    found = copy.deepcopy(FINGERPRINT)
    found["place"]["position"]["line"] = number
    return found


def entry(number, file="calc/core.py", line=3, reason="equivalent: the value is never negative"):
    return {
        "id": "r%06x" % number,
        "digest": acceptance.digest_of(numbered_fingerprint(number)),  # the one of its fingerprint
        "fingerprint": numbered_fingerprint(number),
        "readable": {"file": file, "line": line, "source": "v > hi", "replacement": "v >= hi", "mutator": "Boundary"},
        "reason": reason,
        "run": "demo-mutation-20261202-090000-abcd",
        "date": "2026-12-02T09:00:00Z",
    }


class FormatTest(unittest.TestCase):
    """Row 10: the entries of format 1, in an order that does not depend on the order they were added in."""

    def test_entries_are_ordered_by_file_line_and_id_whatever_the_insertion_order(self):
        entries = [entry(3, "b.py", 1), entry(2, "a.py", 9), entry(1, "a.py", 9), entry(4, "a.py", 10)]
        data = registry.dump(entries)
        self.assertEqual(registry.dump(list(reversed(entries))), data)
        document = json.loads(data)
        self.assertEqual(document["format"], 1)
        self.assertEqual([e["id"] for e in document["entries"]], ["r000001", "r000002", "r000004", "r000003"])
        self.assertEqual(set(document["entries"][0]), {"id", "digest", "fingerprint", "readable", "reason", "run",
                                                        "date"})
        self.assertEqual(set(document["entries"][0]["readable"]),
                         {"file", "line", "source", "replacement", "mutator"})
        self.assertEqual(registry.parse(data), (registry.VALID, document["entries"]))
        # sorted-key JSON: the same entries built with their keys in another order are the same bytes
        turned = [dict(reversed(list(dict(e, readable=dict(reversed(list(e["readable"].items())))).items())))
                  for e in entries]
        self.assertNotEqual(list(turned[0]), list(entries[0]))
        self.assertEqual(registry.dump(turned), data)

    def test_no_absolute_path_and_no_url_in_an_entry(self):
        cases = [("an absolute file", dict(entry(1), readable=dict(entry(1)["readable"], file="/home/me/a.py"))),
                 ("a file that goes up", dict(entry(1), readable=dict(entry(1)["readable"], file="../a.py"))),
                 ("a URL for a file", dict(entry(1), readable=dict(entry(1)["readable"], file="https://x/a.py"))),
                 ("a path for a run", dict(entry(1), run="/home/me/.cache/progon/runs/x")),
                 ("a URL for a run", dict(entry(1), run="https://user:token@example.invalid/x"))]
        for name, bad in cases:
            with self.subTest(name):
                self.assertIsNotNone(registry.entry_problem(bad))
        self.assertIsNone(registry.entry_problem(entry(1)))
        # each field of format 1 out of its form, alone: its problem is told (a string), never an exception
        readable = entry(1)["readable"]
        fields = [("an id that is not r and hex digits", dict(entry(1), id="x1")),
                  ("a digest that is not sha256:<64 hex digits>", dict(entry(1), digest="sha256:xyz")),
                  ("readable with a key more", dict(entry(1), readable=dict(readable, extra=1))),
                  ("an empty file", dict(entry(1), readable=dict(readable, file=""))),
                  ("a line that is a bool", dict(entry(1), readable=dict(readable, line=True))),
                  ("a line before the first", dict(entry(1), readable=dict(readable, line=0))),
                  ("a source that is no string", dict(entry(1), readable=dict(readable, source=5))),
                  ("a blank reason", dict(entry(1), reason="  ")),
                  ("an empty run", dict(entry(1), run="")),
                  ("an empty date", dict(entry(1), date="")),
                  ("a digest of the right form that is another fingerprint's",
                   dict(entry(1), digest=entry(2)["digest"]))]
        for name, bad in fields:
            with self.subTest(name):
                self.assertIsInstance(registry.entry_problem(bad), str)


@unittest.skipUnless(shutil.which("git"), "git is not installed in this environment")
class RegistryCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.root)
        self.repo = self.root / "repo"
        (self.repo / "conf").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.profile = self.repo / "conf" / "demo.toml"
        self.profile.write_text("schema = 1\n")
        self.outside = self.root / "outside"
        self.outside.mkdir()
        self.accepted = self.repo / "conf" / "accepted"
        self.file = self.accepted / "demo.json"

    def apply(self, add=(), drop=(), profile=None):
        return registry.apply(profile or self.profile, "demo", add=add, drop=drop, cwd=self.repo)

    def entries(self):
        status, entries = registry.load(self.file)
        self.assertEqual(status, registry.VALID)
        return entries

    def leftovers(self, directory):
        return sorted(p.name for p in Path(directory).iterdir() if p.name != "demo.json")

    def assert_outside_empty(self):
        self.assertEqual(sorted(p.name for p in self.outside.rglob("*")), [])


class UsableTest(RegistryCase):
    """Row 11: what is at the registry's path, and that only a missing or valid registry is written."""

    def test_missing_and_valid_are_written(self):
        self.assertEqual(registry.load(self.file), (registry.MISSING, []))
        self.apply(add=[entry(1)])
        self.assertEqual(registry.load(self.file)[0], registry.VALID)
        self.apply(add=[entry(2)])
        self.assertEqual([e["id"] for e in self.entries()], ["r000001", "r000002"])
        written = self.file.read_bytes()  # no path of this machine and no URL in what is committed
        self.assertNotIn(str(self.root).encode(), written)
        self.assertNotIn(b"://", written)
        # beside a profile two directories deep, one of them with a space in its name
        nested = self.repo / "my conf" / "sub"
        nested.mkdir(parents=True)
        (nested / "demo.toml").write_text("schema = 1\n")
        self.assertEqual(self.apply(add=[entry(3)], profile=nested / "demo.toml")["written"], True)
        status, entries = registry.load(nested / "accepted" / "demo.json")
        self.assertEqual((status, [e["id"] for e in entries]), (registry.VALID, ["r000003"]))
        # repositories whose names end with a space or an X: the registry is written inside each
        for name in ("ends with a space ", "endsX"):
            with self.subTest(repository=name):
                other = self.root / name
                (other / "conf").mkdir(parents=True)
                subprocess.run(["git", "init", "-q", str(other)], check=True)
                (other / "conf" / "demo.toml").write_text("schema = 1\n")
                registry.apply(other / "conf" / "demo.toml", "demo", add=[entry(4)], cwd=other)
                status, entries = registry.load(other / "conf" / "accepted" / "demo.json")
                self.assertEqual((status, [e["id"] for e in entries]), (registry.VALID, ["r000004"]))
        # a project of 227 characters: its registry's name, and the temporary file's beside it, fit in a file name
        # of 255 bytes, so it is written
        if os.pathconf(self.accepted, "PC_NAME_MAX") == 255:
            project = "p" * 227
            registry.apply(self.profile, project, add=[entry(5)], cwd=self.repo)
            status, entries = registry.load(self.accepted / (project + ".json"))
            self.assertEqual((status, [e["id"] for e in entries]), (registry.VALID, ["r000005"]))

    def test_an_unusable_registry_is_not_written_over(self):
        def with_fingerprint(fingerprint):
            return json.dumps({"format": 1, "entries": [dict(entry(1), fingerprint=fingerprint)]}).encode()

        incomplete = copy.deepcopy(FINGERPRINT)
        del incomplete["place"]["replacement"]
        cases = [("not UTF-8", b"\xff\xfe{}", registry.UNREADABLE),
                 ("not JSON", b"{format: 1", registry.INVALID),
                 ("not a registry", b'{"format": 1, "entries": [{"id": "r1"}]}', registry.INVALID),
                 ("another format", b'{"format": 2, "entries": []}', registry.UNKNOWN_FORMAT),
                 ("a format that is true", b'{"format": true, "entries": []}', registry.INVALID),
                 ("a format that is 1.0", b'{"format": 1.0, "entries": []}', registry.INVALID),
                 ("a format that is text", b'{"format": "1", "entries": []}', registry.INVALID),
                 ("an entry with an empty fingerprint", with_fingerprint({}), registry.INVALID),
                 ("an entry whose fingerprint has no replacement", with_fingerprint(incomplete), registry.INVALID)]
        # format 1 is exactly {"format": 1, "entries": [...]} (registry.py's docstring)
        cases += [("an entry whose digest is another fingerprint's",
                   json.dumps({"format": 1, "entries": [dict(entry(1), digest=entry(2)["digest"])]}).encode(),
                   registry.INVALID),
                  ("an object without format", b'{"entries": []}', registry.INVALID),
                  ("a key besides format and entries", b'{"format": 1, "entries": [], "x": 1}', registry.INVALID)]
        self.accepted.mkdir()
        for name, data, status in cases:
            with self.subTest(name):
                self.file.write_bytes(data)
                self.assertEqual(registry.load(self.file), (status, []))
                before = os.stat(self.file)
                with self.assertRaises(RegistryError) as caught:
                    self.apply(add=[entry(1)])
                self.assertIn(str(self.file), str(caught.exception))
                self.assertEqual(self.file.read_bytes(), data)
                self.assertEqual(os.stat(self.file).st_ino, before.st_ino)
                self.assertEqual(self.leftovers(self.accepted), [])

    def test_a_fifo_in_the_registrys_place_is_unreadable_without_waiting(self):
        """Run in a process of its own under a deadline: a read that waits for a writer would hang the suite."""
        self.accepted.mkdir()
        os.mkfifo(self.file)
        script = (
            "import sys\nsys.path.insert(0, sys.argv[1])\nfrom progon import registry\n"
            "print(registry.load(sys.argv[2])[0])\n"
            "try:\n    registry.apply(sys.argv[3], 'demo', add=[], drop=['r1'], cwd=sys.argv[4])\n"
            "except registry.RegistryError as exc:\n    print('refused', exc)\n")
        result = subprocess.run([sys.executable, "-c", script, ROOT, str(self.file), str(self.profile),
                                 str(self.repo)], capture_output=True, text=True, timeout=60, env=child_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], registry.UNREADABLE)
        self.assertTrue(lines[1].startswith("refused %s is %s" % (self.file, registry.UNREADABLE)), lines[1])
        self.assertTrue(stat.S_ISFIFO(os.lstat(self.file).st_mode))

    def test_a_directory_in_the_registrys_place_is_unreadable(self):
        self.file.mkdir(parents=True)
        self.assertEqual(registry.load(self.file), (registry.UNREADABLE, []))
        with self.assertRaises(RegistryError):
            self.apply(add=[entry(1)])
        self.assertTrue(self.file.is_dir())


class ApplyTest(RegistryCase):
    """Row 12: a repeat, another reason, a drop, and a failed replace."""

    def setUp(self):
        super().setUp()
        self.apply(add=[entry(1), entry(2)])
        self.before = self.file.read_bytes()
        self.inode = os.stat(self.file).st_ino

    def assert_untouched(self):
        self.assertEqual(self.file.read_bytes(), self.before)
        self.assertEqual(os.stat(self.file).st_ino, self.inode)
        self.assertEqual(self.leftovers(self.accepted), [])

    def test_a_repeat_changes_nothing(self):
        repeat = dict(entry(1), run="demo-mutation-20261203-000000-ffff", date="2026-12-03T00:00:00Z")
        self.assertEqual(self.apply(add=[repeat])["written"], False)
        self.assert_untouched()

    def test_another_reason_is_an_error_showing_the_registrys_entry(self):
        with self.assertRaises(RegistryError) as caught:
            self.apply(add=[entry(3), entry(1, reason="it only logs")])
        self.assertEqual(caught.exception.entry, entry(1))
        self.assertIn(entry(1)["reason"], str(caught.exception))
        self.assert_untouched()  # entry 3, valid by itself, is not written either
        # an entry not of the format is refused before the write, beside a valid one: nothing is written
        with self.assertRaises(RegistryError):
            self.apply(add=[entry(3), dict(entry(4), digest="sha256:xyz")])
        self.assert_untouched()

    def test_a_drop_of_an_entry_it_does_not_hold_is_refused(self):
        with self.assertRaises(RegistryError) as caught:
            self.apply(drop=["r000001", "r0000ff"])
        self.assertIn("r0000ff", str(caught.exception))
        self.assert_untouched()
        self.apply(drop=["r000001"])
        self.assertEqual([e["id"] for e in self.entries()], ["r000002"])

    def test_a_failed_replace_keeps_the_registry_and_leaves_no_temporary_file(self):
        with mock.patch("progon.registry.os.replace", side_effect=OSError(errno.EIO, "I/O error")):
            with self.assertRaises(RegistryError):
                self.apply(add=[entry(3)])
        self.assert_untouched()
        # a write that fails before the lock (making accepted/) is the same refusal, with its code
        with mock.patch("progon.registry.os.mkdir", side_effect=OSError(errno.EACCES, "Permission denied")):
            with self.assertRaises(RegistryError) as caught:
                self.apply(add=[entry(3)])
        self.assertEqual(caught.exception.code, registry.UNUSABLE)
        self.assert_untouched()
        # the temporary file's name already taken by a file that is not this write's: refused, both files kept
        taken = self.accepted / (".demo.json.%s.tmp" % ("0" * 16))
        taken.write_bytes(b"not this write's\n")
        with mock.patch("progon.registry.secrets.token_hex", return_value="0" * 16):
            with self.assertRaises(RegistryError):
                self.apply(add=[entry(3)])
        self.assertEqual(taken.read_bytes(), b"not this write's\n")
        self.assertEqual((self.file.read_bytes(), os.stat(self.file).st_ino), (self.before, self.inode))


class ChangedWhileWrittenTest(RegistryCase):
    """The checks under the lock: the directory moved out of the repository before a byte is written, and the
    registry replaced or created after it was read by something that does not take the lock."""

    def setUp(self):
        super().setUp()
        self.real_open, self.real_flock, self.real_fsync = os.open, fcntl.flock, os.fsync

    def test_a_directory_moved_out_of_the_repository_once_locked_gets_no_byte(self):
        self.apply(add=[entry(1)])
        before = self.file.read_bytes()
        created = []

        def recording_open(path, flags, *args, **kwargs):
            if flags & os.O_CREAT:
                created.append(path)
            return self.real_open(path, flags, *args, **kwargs)

        def lock_then_move(fd, operation):
            self.real_flock(fd, operation)
            os.rename(self.accepted, self.outside / "accepted")  # the locked directory, now outside the repository

        with mock.patch("progon.registry.fcntl.flock", side_effect=lock_then_move), \
                mock.patch("progon.registry.os.open", side_effect=recording_open):
            with self.assertRaises(RegistryError) as caught:
                self.apply(add=[entry(2)])
        self.assertIn(str(self.accepted), str(caught.exception))
        self.assertEqual(created, [])  # no temporary file was ever made in the moved directory
        self.assertEqual((self.outside / "accepted" / "demo.json").read_bytes(), before)
        self.assertEqual(self.leftovers(self.outside / "accepted"), [])
        self.assertFalse(self.accepted.exists())
        self.assertEqual(caught.exception.code, registry.CHANGED)  # registry-changed (client/docs/model.md)

        # the profile's directory itself moved out once the new accepted/ in it is locked: the same refusal
        def lock_then_move_the_profiles_directory(fd, operation):
            self.real_flock(fd, operation)
            os.rename(self.repo / "conf", self.outside / "conf")

        with mock.patch("progon.registry.fcntl.flock", side_effect=lock_then_move_the_profiles_directory), \
                mock.patch("progon.registry.os.open", side_effect=recording_open):
            with self.assertRaises(RegistryError) as caught:
                self.apply(add=[entry(2)])
        self.assertEqual(caught.exception.code, registry.CHANGED)
        self.assertEqual(created, [])
        self.assertEqual(sorted(p.name for p in (self.outside / "conf" / "accepted").iterdir()), [])

    def swapped_once_locked(self, swap, profile=None):
        """apply(add=[entry 2]) over a registry of entry 1 whose way `swap` changes right after the lock is taken:
        the refusal, with no file created on the way."""
        self.apply(add=[entry(1)], profile=profile)
        created = []

        def recording_open(path, flags, *args, **kwargs):
            if flags & os.O_CREAT:
                created.append(path)
            return self.real_open(path, flags, *args, **kwargs)

        def lock_then_swap(fd, operation):
            self.real_flock(fd, operation)
            swap()

        with mock.patch("progon.registry.fcntl.flock", side_effect=lock_then_swap), \
                mock.patch("progon.registry.os.open", side_effect=recording_open):
            with self.assertRaises(RegistryError) as caught:
                self.apply(add=[entry(2)], profile=profile)
        self.assertEqual(created, [])
        return caught.exception

    def test_a_directory_on_the_way_swapped_for_a_link_once_locked_gets_no_byte(self):
        """The profile's directory replaced by a link to itself, moved: the way goes through a link (OUTSIDE), though
        it leads to the locked directory; and accepted/ replaced by another real directory (CHANGED)."""
        held = self.repo / "conf.held"

        def through_a_link():
            os.rename(self.repo / "conf", held)
            os.symlink(held, self.repo / "conf")

        self.assertEqual(self.swapped_once_locked(through_a_link).code, registry.OUTSIDE)
        status, entries = registry.load(held / "accepted" / "demo.json")
        self.assertEqual((status, [e["id"] for e in entries]), (registry.VALID, ["r000001"]))
        os.unlink(self.repo / "conf")
        os.rename(held, self.repo / "conf")

        def another_directory():
            os.rename(self.accepted, self.repo / "conf" / "accepted.held")
            self.accepted.mkdir()

        self.assertEqual(self.swapped_once_locked(another_directory).code, registry.CHANGED)
        self.assertEqual(list(self.accepted.iterdir()), [])

        # a link on the way is refused with the paths (the module's docstring): the component that is a link or no
        # directory, and the repository it writes only through
        def refused_at(exc, component):
            self.assertEqual(exc.code, registry.OUTSIDE)
            self.assertTrue(str(exc).startswith("%s is a link or not a directory: " % component), str(exc))
            self.assertTrue(str(exc).endswith(" of %s" % self.repo), str(exc))

        def accepted_a_link():
            os.rename(self.accepted, self.repo / "conf" / "accepted.linked")
            os.symlink(self.outside, self.accepted)

        refused_at(self.swapped_once_locked(accepted_a_link), self.accepted)
        self.assert_outside_empty()
        os.unlink(self.accepted)
        os.rename(self.repo / "conf" / "accepted.linked", self.accepted)

        def a_file_for_the_profiles_directory():
            os.rename(self.repo / "conf", self.repo / "conf.filed")
            (self.repo / "conf").write_text("a file\n")

        refused_at(self.swapped_once_locked(a_file_for_the_profiles_directory), self.repo / "conf")
        os.unlink(self.repo / "conf")
        os.rename(self.repo / "conf.filed", self.repo / "conf")

        # the first of three directories on the way swapped for a link to itself: that one is named
        deep = self.repo / "a" / "b" / "c"
        deep.mkdir(parents=True)
        (deep / "demo.toml").write_text("schema = 1\n")

        def first_a_link():
            os.rename(self.repo / "a", self.repo / "a.held")
            os.symlink(self.repo / "a.held", self.repo / "a")

        refused_at(self.swapped_once_locked(first_a_link, profile=deep / "demo.toml"), self.repo / "a")
        os.unlink(self.repo / "a")
        os.rename(self.repo / "a.held", self.repo / "a")
        before = (deep / "accepted" / "demo.json").read_bytes()

        # the same swap before the lock, once the repository's boundary is found: refused alike, nothing written
        real_boundary = registry.boundary

        def boundary_then_swap(*args, **kwargs):
            found = real_boundary(*args, **kwargs)
            first_a_link()
            return found

        with mock.patch.object(registry, "boundary", side_effect=boundary_then_swap):
            with self.assertRaises(RegistryError) as caught:
                self.apply(add=[entry(2)], profile=deep / "demo.toml")
        refused_at(caught.exception, self.repo / "a")
        self.assertEqual((self.repo / "a.held" / "b" / "c" / "accepted" / "demo.json").read_bytes(), before)
        self.assertEqual(self.leftovers(self.repo / "a.held" / "b" / "c" / "accepted"), [])

    def replace_registry_while_writing(self, text):
        def fsync_then_replace(fd):
            self.real_fsync(fd)
            other = self.accepted / "other.json"
            other.write_text(text)
            os.rename(other, self.file)  # what a checkout or an editor does, without the lock

        return mock.patch("progon.registry.os.fsync", side_effect=fsync_then_replace)

    def test_a_registry_replaced_after_it_was_read_is_not_written_over(self):
        self.apply(add=[entry(1)])
        with self.replace_registry_while_writing("checked out\n"):
            with self.assertRaises(RegistryError) as caught:
                self.apply(add=[entry(2)])
        self.assertIn(str(self.file), str(caught.exception))
        self.assertEqual(self.file.read_text(), "checked out\n")
        self.assertEqual(self.leftovers(self.accepted), [])
        self.assertEqual(caught.exception.code, registry.CHANGED)  # registry-changed (client/docs/model.md)

    def test_a_registry_that_appears_after_it_was_found_missing_is_not_written_over(self):
        with self.replace_registry_while_writing("made meanwhile\n"):
            with self.assertRaises(RegistryError):
                self.apply(add=[entry(1)])
        self.assertEqual(self.file.read_text(), "made meanwhile\n")
        self.assertEqual(self.leftovers(self.accepted), [])
        # a link that leads nowhere appears in its place: something is there now, where nothing was read
        os.unlink(self.file)
        nowhere = self.outside / "nowhere.json"

        def fsync_then_link(fd):
            self.real_fsync(fd)
            os.symlink(nowhere, self.file)

        with mock.patch("progon.registry.os.fsync", side_effect=fsync_then_link):
            with self.assertRaises(RegistryError) as caught:
                self.apply(add=[entry(1)])
        self.assertEqual(caught.exception.code, registry.CHANGED)
        self.assertEqual(os.readlink(self.file), str(nowhere))
        self.assertEqual(self.leftovers(self.accepted), [])
        self.assert_outside_empty()


def blocked_on(test, directory, pids, timeout=60):
    """Wait until every one of `pids` waits for an flock of `directory` (/proc/locks: a `->` line with its inode)."""
    if not os.path.exists("/proc/locks"):
        test.skipTest("/proc/locks is not there: a waiting flock cannot be seen")
    inode = os.stat(directory).st_ino
    deadline = time.monotonic() + timeout
    while True:
        waiting = set()
        with open("/proc/locks") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) > 6 and fields[1] == "->" and fields[2] == "FLOCK" \
                        and int(fields[6].rsplit(":", 1)[1]) == inode:
                    waiting.add(int(fields[5]))
        if set(pids) <= waiting:
            return
        if time.monotonic() > deadline:
            test.fail("the writers %s never waited for the lock of %s (waiting: %s)" % (pids, directory, waiting))
        time.sleep(0.01)


# argv: checkout, repository, profile, entry number, fingerprint (JSON). Exit 3 on a refusal.
WRITER = """
import json
import sys
sys.path.insert(0, sys.argv[1])
from progon import acceptance, registry
number = int(sys.argv[4])
fingerprint = json.loads(sys.argv[5])
entry = {"id": "r%06x" % number, "digest": acceptance.digest_of(fingerprint), "fingerprint": fingerprint,
         "readable": {"file": "calc/core.py", "line": number, "source": "a", "replacement": "b", "mutator": "M"},
         "reason": "equivalent", "run": "demo-mutation-x", "date": "2026-12-02T09:00:00Z"}
try:
    registry.apply(sys.argv[3], "demo", add=[entry], cwd=sys.argv[2])
except registry.RegistryError as exc:
    print("refused: %s" % exc)
    sys.exit(3)
"""

WRITERS = 4


class HeldLockCase(RegistryCase):
    def setUp(self):
        super().setUp()
        self.accepted.mkdir()
        self.lock = os.open(self.accepted, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(self.release)
        fcntl.flock(self.lock, fcntl.LOCK_EX)

    def release(self):
        if self.lock is not None:
            os.close(self.lock)
            self.lock = None

    def writers(self, numbers):
        return [subprocess.Popen([sys.executable, "-I", "-c", WRITER, ROOT, str(self.repo), str(self.profile),
                                  str(n), json.dumps(numbered_fingerprint(n))], stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT) for n in numbers]


class ConcurrentWriteTest(HeldLockCase):
    """Row 13: writers wait for the lock of the directory, then each adds its entry; none is lost."""

    def test_writers_wait_for_the_lock_and_lose_no_entry(self):
        processes = self.writers(range(1, WRITERS + 1))
        blocked_on(self, self.accepted, [p.pid for p in processes])  # started, and waiting: before the release
        time.sleep(0.5)
        self.assertEqual([p.poll() for p in processes], [None] * WRITERS)
        self.assertFalse(self.file.exists())  # nothing written while the lock is held
        self.release()
        for process in processes:
            output = process.communicate(timeout=120)[0].decode()
            self.assertEqual(process.returncode, 0, output)
        self.assertEqual(sorted(e["id"] for e in self.entries()), ["r%06x" % n for n in range(1, WRITERS + 1)])
        self.assertEqual(self.leftovers(self.accepted), [])


class BoundaryTest(RegistryCase):
    """Row 14: the registry is written only inside the repository of the working directory, through no link."""

    def refused(self, profile=None):
        with self.assertRaises(RegistryError) as caught:
            self.apply(add=[entry(1)], profile=profile)
        self.assert_outside_empty()
        return str(caught.exception)

    def code(self, profile=None):
        """The code of the refused write (registry.py: OUTSIDE ... CHANGED)."""
        with self.assertRaises(RegistryError) as caught:
            self.apply(add=[entry(1)], profile=profile)
        return caught.exception.code

    def elsewhere(self):
        """A profile's directory outside the repository."""
        directory = self.root / "elsewhere"
        directory.mkdir()
        (directory / "demo.toml").write_text("schema = 1\n")
        return directory

    def test_a_profile_outside_the_repository(self):
        directory = self.elsewhere()
        message = self.refused(directory / "demo.toml")
        self.assertIn(str(directory / "demo.toml"), message)
        self.assertIn(str(self.repo), message)
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["demo.toml"])  # no accepted/ made there
        self.assertEqual(self.code(directory / "demo.toml"), registry.OUTSIDE)
        # a profile in the repository whose directory is not there: NO_PROFILE, nothing made
        self.assertEqual(self.code(self.repo / "nowhere" / "demo.toml"), registry.NO_PROFILE)
        self.assertFalse((self.repo / "nowhere").exists())
        self.assertIn(str(self.repo / "nowhere"), self.refused(self.repo / "nowhere" / "demo.toml"))  # with its path

    def test_a_link_at_the_profile_s_name_is_not_followed_to_choose_the_registry(self):
        # (progon-344) the repository's profile named for a temporary one's run need not be there: a link in its
        # place must not move the write away from the `accepted/` the reads use (registry.path)
        os.symlink("conf/demo.toml", self.repo / "linked.toml")
        result = registry.apply(self.repo / "linked.toml", "demo", add=[entry(1)], cwd=self.repo)
        self.assertEqual(result["path"], registry.path(self.repo / "linked.toml", "demo"))
        self.assertEqual(result["path"], str(self.repo / "accepted" / "demo.json"))
        self.assertFalse(self.accepted.exists())

    def test_accepted_is_a_link_out(self):
        os.symlink(self.outside, self.accepted)
        self.assertIn(str(self.accepted), self.refused())
        # the refusal names the link itself, with its path, and is OUTSIDE (through a link)
        self.assertTrue(self.refused().startswith("%s is a link or not a directory" % self.accepted), self.refused())
        self.assertEqual(self.code(), registry.OUTSIDE)
        self.assertTrue(self.refused().endswith(" of %s" % self.repo), self.refused())  # and the repository's path
        # a regular file in accepted/'s place is no directory: the same refusal, the file kept
        self.accepted.unlink()
        self.accepted.write_text("a file\n")
        self.assertEqual(self.code(), registry.OUTSIDE)
        self.assertEqual(self.accepted.read_text(), "a file\n")

    def test_a_directory_on_the_way_is_a_link_out(self):
        directory = self.elsewhere()
        os.symlink(directory, self.repo / "linked")
        message = self.refused(self.repo / "linked" / "demo.toml")
        self.assertIn(str(directory), message)
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["demo.toml"])

    def test_the_registry_is_a_link_out(self):
        self.accepted.mkdir()
        target = self.outside / "demo.json"
        target.write_text("{}")
        os.symlink(target, self.file)
        message = self.refused_keeping(target)
        self.assertIn(str(self.file), message)
        self.assertEqual(self.code(), registry.OUTSIDE)  # through a link (registry.py: OUTSIDE)
        self.assertEqual(target.read_text(), "{}")

    def refused_keeping(self, target):
        with self.assertRaises(RegistryError) as caught:
            self.apply(add=[entry(1)])
        self.assertEqual(target.read_text(), "{}")
        self.assertEqual(sorted(p.name for p in self.outside.iterdir()), ["demo.json"])
        return str(caught.exception)

    def test_without_git(self):
        shutil.rmtree(self.repo / ".git")
        with self.assertRaises(RegistryError):
            self.apply(add=[entry(1)])
        self.assertFalse(self.accepted.exists())
        self.assertEqual(self.code(), registry.OUTSIDE)  # not inside the repository of the working directory
        self.assertIn(str(self.repo), self.refused())  # which is named


class SwapTest(RegistryCase):
    """Rows 15 and 15a: `accepted/` replaced by a link out, after the check or while the writer waits."""

    def test_a_swap_right_before_the_replace_writes_into_the_checked_directory(self):
        self.apply(add=[entry(1)])  # the positive control: an ordinary write
        self.assertEqual([e["id"] for e in self.entries()], ["r000001"])
        real_replace = os.replace

        def swap_then_replace(*args, **kwargs):
            os.rename(self.accepted, self.repo / "conf" / "accepted.old")
            os.symlink(self.outside, self.accepted)
            return real_replace(*args, **kwargs)

        with mock.patch("progon.registry.os.replace", side_effect=swap_then_replace):
            self.apply(add=[entry(2)])
        old = self.repo / "conf" / "accepted.old"
        status, entries = registry.load(old / "demo.json")
        self.assertEqual((status, [e["id"] for e in entries]), (registry.VALID, ["r000001", "r000002"]))
        self.assertEqual(self.leftovers(old), [])
        self.assert_outside_empty()


class EarlySwapTest(HeldLockCase):
    def test_a_swap_while_the_writer_waits_is_refused_without_a_write(self):
        self.file.write_bytes(registry.dump([entry(1)]))
        before = self.file.read_bytes()
        [process] = self.writers([2])
        blocked_on(self, self.accepted, [process.pid])
        held = self.repo / "conf" / "accepted.held"
        os.rename(self.accepted, held)
        os.symlink(self.outside, self.accepted)
        self.release()
        output = process.communicate(timeout=120)[0].decode()
        self.assertEqual(process.returncode, 3, output)
        self.assertEqual((held / "demo.json").read_bytes(), before)
        self.assertEqual(self.leftovers(held), [])
        self.assert_outside_empty()

    def test_another_real_directory_in_its_place_while_the_writer_waits_is_refused(self):
        """No link on the way: only the comparison of the locked directory with the one the way leads to refuses."""
        self.file.write_bytes(registry.dump([entry(1)]))
        before = self.file.read_bytes()
        [process] = self.writers([2])
        blocked_on(self, self.accepted, [process.pid])
        held = self.repo / "conf" / "accepted.held"
        os.rename(self.accepted, held)
        self.accepted.mkdir()  # a real directory, another one
        self.release()
        output = process.communicate(timeout=120)[0].decode()
        self.assertEqual(process.returncode, 3, output)
        self.assertIn("replaced", output)
        self.assertEqual((held / "demo.json").read_bytes(), before)
        self.assertEqual(self.leftovers(held), [])
        self.assertEqual(list(self.accepted.iterdir()), [])
        self.assert_outside_empty()


if __name__ == "__main__":
    unittest.main()
