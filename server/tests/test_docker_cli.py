"""The docker CLI wrapper: what counts as an absent object."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon_server.docker import Docker
from progon_server.errors import ProgonError


def completed(returncode, stderr=b"", stdout=b""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


class AbsentObjectTest(unittest.TestCase):
    def inspect(self, method, stderr):
        with mock.patch("subprocess.run", return_value=completed(1, stderr)):
            return getattr(Docker(), method)("x")

    def test_every_kind_the_daemon_words_as_absent_is_none(self):
        # Wordings of docker 29 / 26: the volume one is lower case (that left a release cleanup_pending).
        for method, stderr in (("inspect_volume", b"Error response from daemon: get x: no such volume"),
                               ("inspect_container", b"Error response from daemon: No such container: x"),
                               ("inspect_network", b"Error response from daemon: network x not found"),
                               ("image_inspect", b"Error response from daemon: No such image: x")):
            with self.subTest(method):
                self.assertIsNone(self.inspect(method, stderr))

    def test_any_other_failure_is_still_a_docker_error(self):
        with self.assertRaises(ProgonError) as caught:
            self.inspect("inspect_volume", b"Error response from daemon: permission denied")
        self.assertEqual(caught.exception.code, "docker_error")


class CopyTest(unittest.TestCase):
    """A file of a container read and written through `docker cp`'s tar stream (progon-128)."""

    @staticmethod
    def tar(*members):
        import io
        import tarfile
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:") as archive:
            for info, data in members:
                archive.addfile(info, None if data is None else io.BytesIO(data))
        return buffer.getvalue()

    def test_a_regular_file_is_its_bytes_anything_else_is_none(self):
        import tarfile
        regular = tarfile.TarInfo("passwd")
        regular.size = 5
        link = tarfile.TarInfo("passwd")
        link.type, link.linkname = tarfile.SYMTYPE, "../usr/passwd"
        for reply, expected in ((completed(0, stdout=self.tar((regular, b"root\n"))), b"root\n"),
                                (completed(0, stdout=self.tar((link, None))), None),
                                (completed(0, stdout=b"not a tar"), None),
                                (completed(1, b"Error response from daemon: Could not find the file"), None)):
            with self.subTest(expected=expected), mock.patch("subprocess.run", return_value=reply) as run:
                self.assertEqual(Docker().read_file("c1", "/etc/passwd"), expected)
                self.assertEqual(run.call_args.args[0], ["docker", "cp", "c1:/etc/passwd", "-"])
        with mock.patch("subprocess.run", return_value=completed(0, stdout=self.tar((regular, b"root\n")))):
            self.assertIsNone(Docker().read_file("c1", "/etc/passwd", limit=4))

    def test_files_are_written_as_root_s_with_mode_0644_into_the_directory(self):
        import io
        import tarfile
        with mock.patch("subprocess.run", return_value=completed(0)) as run:
            Docker().write_files("c1", "/etc", {"passwd": b"a\n", "group": b"b\n"})
        self.assertEqual(run.call_args.args[0], ["docker", "cp", "-", "c1:/etc"])
        with tarfile.open(fileobj=io.BytesIO(run.call_args.kwargs["input"]), mode="r:") as archive:
            members = {m.name: (m.mode, m.uid, m.gid, archive.extractfile(m).read()) for m in archive.getmembers()}
        self.assertEqual(members, {"group": (0o644, 0, 0, b"b\n"), "passwd": (0o644, 0, 0, b"a\n")})


class ImageRemovalTest(unittest.TestCase):
    def test_an_image_or_a_tag_is_removed_unforced_and_without_its_parents(self):
        # Forced, the daemon would take every reference of the image; without --no-prune also its untagged parents,
        # which may be another owner's.
        for method, ref in (("remove_image", "sha256:" + "d" * 64), ("untag_image", "pg-0123456789ab/build:x")):
            with self.subTest(method), mock.patch("subprocess.run", return_value=completed(0)) as run:
                self.assertTrue(getattr(Docker(), method)(ref))
                self.assertEqual(run.call_args.args[0], ["docker", "image", "rm", "--no-prune", ref])

    def test_untagged_images_are_listed_by_every_label(self):
        with mock.patch("subprocess.run", return_value=completed(0, stdout=b"sha256:b\nsha256:a\n")) as run:
            self.assertEqual(Docker().list_dangling_images(["progon.grant=g", "progon.owner=alice"]),
                             ["sha256:a", "sha256:b"])
        self.assertEqual(run.call_args.args[0], ["docker", "image", "ls", "-q", "--no-trunc", "--filter", "dangling=true",
                                                 "--filter", "label=progon.grant=g", "--filter", "label=progon.owner=alice"])


@unittest.skipUnless(shutil.which("sh"), "needs sh")
class LogsTest(unittest.TestCase):
    def test_no_bytes_asked_is_an_empty_tail_with_the_total(self):
        base = Path(tempfile.mkdtemp(prefix="progon-docker-test-"))
        self.addCleanup(shutil.rmtree, base)
        binary = base / "docker"
        binary.write_text("#!/bin/sh\nprintf 'line one\\nline two\\n'\n")
        os.chmod(binary, 0o755)
        self.assertEqual(Docker(str(binary)).logs("c", 0), (b"", 18))
        self.assertEqual(Docker(str(binary)).logs("c", 4), (b"two\n", 18))


if __name__ == "__main__":
    unittest.main()
