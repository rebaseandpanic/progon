"""The docker CLI wrapper: what counts as an absent object."""

import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from progon_server.broker.docker_api import DockerError
from progon_server.docker import Docker
from progon_server.errors import ProgonError
from progon_server.imagestore import Stopped

from tests.support import FakeClock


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

    def fake_docker(self, directory, script):
        """A `docker` that runs the sh `script` (its arguments in "$@"), and the Docker that calls it."""
        binary = Path(directory) / "docker"
        binary.write_text("#!/bin/sh\n" + script)
        binary.chmod(0o755)
        docker = Docker()
        docker.binary = str(binary)
        return docker

    def test_a_regular_file_is_its_bytes_mode_and_owner_anything_else_is_none(self):
        import tarfile
        regular = tarfile.TarInfo("passwd")
        regular.size, regular.mode, regular.uid, regular.gid = 5, 0o640, 0, 42
        link = tarfile.TarInfo("passwd")
        link.type, link.linkname = tarfile.SYMTYPE, "../usr/passwd"
        with tempfile.TemporaryDirectory() as directory:
            for stream, code, expected in ((self.tar((regular, b"root\n")), 0, (b"root\n", 0o640, 0, 42)),
                                           (self.tar((link, None)), 0, None),
                                           (b"not a tar", 0, None),
                                           (b"", 1, None)):
                with self.subTest(expected=expected):
                    (Path(directory) / "stream").write_bytes(stream)
                    docker = self.fake_docker(directory, 'echo "$@" > "%s/args"\ncat "%s/stream"\nexit %d\n'
                                              % (directory, directory, code))
                    found = docker.read_file("c1", "/etc/passwd")
                    self.assertEqual(None if found is None else tuple(found), expected)
                    self.assertEqual((Path(directory) / "args").read_text(), "cp c1:/etc/passwd -\n")

    def test_a_stream_over_the_limit_is_not_read_to_its_end_and_its_copy_is_killed(self):
        with tempfile.TemporaryDirectory() as directory:
            # endless output that would never end by itself
            docker = self.fake_docker(directory, "exec yes progon\n")
            started = time.monotonic()
            self.assertIsNone(docker.read_file("c1", "/etc/passwd", limit=1024))
            self.assertLess(time.monotonic() - started, 30)

    def test_a_copy_that_says_nothing_ends_at_its_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            docker = self.fake_docker(directory, "exec sleep 60\n")
            started = time.monotonic()
            self.assertIsNone(docker.read_file("c1", "/etc/passwd", timeout=1))
            self.assertLess(time.monotonic() - started, 30)

    def test_an_inflight_image_untag_can_be_cancelled(self):
        with tempfile.TemporaryDirectory() as directory:
            docker = self.fake_docker(directory, "exec sleep 60\n")
            stops = iter((None, None, "cancelled"))
            with self.assertRaises(Stopped) as stopped:
                docker.untag_image("progon-image:key", stop=lambda: next(stops))
            self.assertEqual(stopped.exception.reason, "cancelled")

    def test_files_are_written_with_their_mode_and_owner_into_the_directory(self):
        import io
        import tarfile
        from progon_server.docker import AccountFile
        with mock.patch("subprocess.run", return_value=completed(0)) as run:
            Docker().write_files("c1", "/etc", {"passwd": AccountFile(b"a\n", 0o640, 0, 42),
                                                "group": AccountFile(b"b\n", 0o644, 0, 0)})
        self.assertEqual(run.call_args.args[0], ["docker", "cp", "-", "c1:/etc"])
        with tarfile.open(fileobj=io.BytesIO(run.call_args.kwargs["input"]), mode="r:") as archive:
            members = {m.name: (m.mode, m.uid, m.gid, archive.extractfile(m).read()) for m in archive.getmembers()}
        self.assertEqual(members, {"group": (0o644, 0, 0, b"b\n"), "passwd": (0o640, 0, 42, b"a\n")})


class ImageRemovalTest(unittest.TestCase):
    def test_a_host_pull_returns_the_registry_reply_for_the_requested_platform(self):
        reply = b"Digest: sha256:" + b"a" * 64 + b"\n"
        with mock.patch("subprocess.run", return_value=completed(0, stdout=reply)) as run:
            self.assertEqual(Docker().pull("example.test/project:latest", "linux/arm64", 19), reply)
        self.assertEqual(run.call_args.args[0],
                         ["docker", "pull", "--platform", "linux/arm64", "example.test/project:latest"])
        self.assertEqual(run.call_args.kwargs["timeout"], 19)

    def test_disk_usage_names_the_tags_and_unique_bytes_of_each_image(self):
        used_id = "sha256:" + "d" * 64
        unused_id = "sha256:" + "e" * 64
        usage = {"Images": [{"Id": used_id, "RepoTags": ["example:1", "alias:1"], "Size": 100, "SharedSize": 40},
                            {"Id": unused_id, "RepoTags": None, "Size": 200, "SharedSize": 0}]}
        for stop in (None, lambda: None):
            with self.subTest(watched=stop is not None), mock.patch("progon_server.docker.DockerClient") as client:
                request = client.return_value.json
                request.return_value = usage
                found = Docker().image_disk_usage(stop=stop)
                self.assertEqual(found, {"example:1": (used_id, 60), "alias:1": (used_id, 60)})
                self.assertEqual(request.call_args.args, ("GET", "/v1.48/system/df"))

    def test_inventory_deadline_interrupts_an_unfinished_disk_usage_read(self):
        reading = threading.Event()
        disconnected = threading.Event()
        connection = mock.Mock()
        connection.sock.shutdown.side_effect = lambda how: disconnected.set()

        def unfinished_read(method, path, *, opened):
            opened(connection)
            reading.set()
            self.assertTrue(disconnected.wait(5))
            raise OSError("the disk usage read was interrupted")

        with mock.patch("progon_server.docker.DockerClient") as client:
            client.return_value.json.side_effect = unfinished_read
            with self.assertRaises(Stopped) as caught:
                Docker().image_disk_usage(stop=lambda: "inventory_timeout" if reading.is_set() else None)
        self.assertEqual(caught.exception.reason, "inventory_timeout")
        self.assertTrue(disconnected.is_set())

    def test_external_stop_wins_when_the_watcher_and_caller_observe_different_reasons(self):
        for first, last in (("cancelled", "inventory_timeout"), ("inventory_timeout", "cancelled")):
            with self.subTest(first=first, last=last):
                reason = None
                disconnected = threading.Event()
                connection = mock.Mock()
                connection.sock.shutdown.side_effect = lambda how: disconnected.set()

                def complete_read(method, path, *, opened):
                    nonlocal reason
                    opened(connection)
                    reason = first
                    if not disconnected.wait(5):
                        raise OSError("the watcher did not interrupt the connection")
                    reason = last
                    return {"Images": []}

                with mock.patch("progon_server.docker.DockerClient") as client:
                    client.return_value.json.side_effect = complete_read
                    with self.assertRaises(Stopped) as caught:
                        Docker().image_disk_usage(stop=lambda: reason)
                self.assertEqual(caught.exception.reason, "cancelled")
                self.assertTrue(disconnected.is_set())

    def test_disk_usage_rejects_a_response_without_an_inventory_object(self):
        for document in (None, "incomplete JSON"):
            with self.subTest(document=document), mock.patch("progon_server.docker.DockerClient") as client:
                client.return_value.json.return_value = document
                with self.assertRaises(ProgonError) as caught:
                    Docker().image_disk_usage()
                self.assertEqual(caught.exception.code, "docker_error")
                self.assertEqual(caught.exception.details["command"], "system/df")
                self.assertIsInstance(caught.exception.message, str)

    def test_disk_usage_classifies_transport_and_daemon_failures(self):
        for failure, code in ((OSError("socket timed out"), "docker_unavailable"),
                              (DockerError(503, "disk usage unavailable"), "docker_error")):
            with self.subTest(code=code), mock.patch("progon_server.docker.DockerClient") as client:
                client.return_value.json.side_effect = failure
                with self.assertRaises(ProgonError) as caught:
                    Docker().image_disk_usage()
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(caught.exception.details["command"], "system/df")
                self.assertIsInstance(caught.exception.to_json()["error"]["message"], str)

    def test_disk_usage_skips_malformed_records_before_a_valid_image(self):
        image_id = "sha256:" + "d" * 64
        rows = [None, {"RepoTags": ["missing-id:1"]}, {"Id": 10, "RepoTags": ["numeric-id:1"]},
                {"Id": image_id, "RepoTags": ["valid:1", 10], "Size": 100, "SharedSize": 40}]
        with mock.patch("progon_server.docker.DockerClient") as client:
            client.return_value.json.return_value = {"Images": rows}
            self.assertEqual(Docker().image_disk_usage(), {"valid:1": (image_id, 60)})

    def test_disk_usage_handles_unknown_and_zero_sizes(self):
        image_id = "sha256:" + "d" * 64
        for sizes, expected in (({"Size": 100}, 100),
                                ({"Size": 100, "SharedSize": -1}, 100),
                                ({}, 0),
                                ({"Size": 0, "SharedSize": 0}, 0),
                                ({"Size": 10, "SharedSize": 15}, 0)):
            with self.subTest(sizes=sizes), mock.patch("progon_server.docker.DockerClient") as client:
                client.return_value.json.return_value = {
                    "Images": [{"Id": image_id, "RepoTags": ["image:1"], **sizes}]}
                self.assertEqual(Docker().image_disk_usage(), {"image:1": (image_id, expected)})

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

    def test_the_image_inventory_lists_every_image_without_truncating_ids(self):
        tagged, untagged = "sha256:" + "a" * 64, "sha256:" + "b" * 64
        reply = ("%s\n%s\n%s\n" % (tagged, untagged, tagged)).encode()
        with mock.patch("subprocess.run", return_value=completed(0, stdout=reply)) as run:
            self.assertEqual(Docker().image_ids(), {tagged, untagged})
        self.assertEqual(run.call_args.args[0], ["docker", "image", "ls", "--all", "--quiet", "--no-trunc"])

    def test_the_image_inventory_stops_on_cancellation_or_its_three_second_deadline(self):
        for reason, error in ((None, ProgonError), ("cancelled", Stopped)):
            with self.subTest(reason=reason):
                clock = FakeClock(0)

                def stop():
                    return reason if clock.now else None

                def communicate(*, input, timeout):
                    if not clock.now:
                        clock.advance(3)
                        raise subprocess.TimeoutExpired("docker image ls", timeout)
                    return b"sha256:a\n", b""

                with mock.patch("progon_server.docker.time.monotonic", clock), \
                        mock.patch("subprocess.Popen") as popen, \
                        mock.patch("subprocess.run", return_value=completed(0, stdout=b"sha256:a\n")):
                    process = popen.return_value.__enter__.return_value
                    process.returncode = 0
                    process.poll.return_value = 0
                    process.communicate.side_effect = communicate
                    with self.assertRaises(error) as caught:
                        Docker().image_ids(stop=stop)
                if reason:
                    self.assertEqual(caught.exception.reason, reason)
                else:
                    self.assertEqual(caught.exception.code, "docker_unavailable")
                    self.assertEqual(caught.exception.details["command"], "image")
                    self.assertEqual(caught.exception.details["timeout_seconds"], 3)

    def test_the_container_inventory_counts_images_used_by_stopped_containers(self):
        running, stopped = "sha256:" + "a" * 64, "sha256:" + "b" * 64
        rows = [{"ImageID": running, "State": "running"}, {"ImageID": stopped, "State": "exited"}]
        with mock.patch("progon_server.docker.DockerClient") as client:
            request = client.return_value.json
            request.return_value = rows
            self.assertEqual(Docker().container_image_ids(), {running, stopped})
        request.assert_called_once_with("GET", "/containers/json?all=1")

    def test_the_container_inventory_refuses_rows_without_an_image_id(self):
        for invalid in ({}, {"ImageID": 3}, None):
            with self.subTest(invalid=invalid), mock.patch("progon_server.docker.DockerClient") as client:
                client.return_value.json.return_value = [{"ImageID": "sha256:" + "a" * 64}, invalid]
                with self.assertRaises(ProgonError) as failed:
                    Docker().container_image_ids()
                self.assertEqual(failed.exception.code, "docker_error")

    def test_recovery_inventory_asks_for_dangling_images_with_the_grant_label(self):
        images = [{"Id": "sha256:" + "d" * 64, "Labels": {"progon.grant": "g"}, "Created": 42}]
        with mock.patch("progon_server.docker.DockerClient") as client:
            request = client.return_value.json
            request.return_value = images
            self.assertEqual(Docker().dangling_image_summaries("progon.grant"), images)
            method, url = request.call_args.args
        path = urlsplit(url)
        self.assertEqual((method, path.path), ("GET", "/images/json"))
        self.assertEqual(json.loads(parse_qs(path.query)["filters"][0]),
                         {"dangling": ["true"], "label": ["progon.grant"]})

    def test_the_owned_image_inventory_queries_docker_for_the_root_label(self):
        label = "progon.image.root=1234567890abcdef"
        images = [{"Id": "sha256:" + "e" * 64, "Created": 42}]
        with mock.patch("progon_server.docker.DockerClient") as client:
            request = client.return_value.json
            request.return_value = images
            self.assertEqual(Docker().labelled_image_summaries(label, lambda: None), images)
            method, url = request.call_args.args
        path = urlsplit(url)
        self.assertEqual((method, path.path), ("GET", "/images/json"))
        query = parse_qs(path.query)
        self.assertEqual(query["all"], ["1"])
        self.assertEqual(json.loads(query["filters"][0]), {"label": [label]})

    def test_the_owned_image_inventory_stops_before_querying_docker(self):
        with mock.patch("progon_server.docker.DockerClient") as client, self.assertRaises(Stopped) as stopped:
            Docker().labelled_image_summaries("progon.image.root", lambda: "budget")
        self.assertEqual(stopped.exception.reason, "budget")
        client.assert_not_called()

    def test_inventory_requests_interrupt_a_socket_waiting_for_a_reply(self):
        docker = Docker()
        for inventory, args in ((docker.labelled_image_summaries, ("progon.image.root",)),
                                (docker.container_image_ids, ())):
            with self.subTest(inventory=inventory.__name__):
                reading = threading.Event()
                shutdown = threading.Event()
                connection = mock.Mock()
                connection.sock.shutdown.side_effect = lambda _: shutdown.set()

                def wait_for_reply(method, url, *, opened=None):
                    if opened is None:
                        return []
                    opened(connection)
                    reading.set()
                    if not shutdown.wait(10):
                        raise OSError("the watcher did not interrupt the connection")
                    raise OSError("the response stream was interrupted")

                with mock.patch("progon_server.docker.DockerClient") as client:
                    client.return_value.json.side_effect = wait_for_reply
                    with self.assertRaises(Stopped) as stopped:
                        inventory(*args, stop=lambda: "budget" if reading.is_set() else None)
                self.assertEqual(stopped.exception.reason, "budget")
                connection.sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)

    def test_recovery_reads_the_newest_image_history_command_or_skips_absent_images(self):
        image_id = "sha256:" + "e" * 64
        command = "/bin/sh -c #(nop)  LABEL progon.grant=g"
        with mock.patch("progon_server.docker.DockerClient") as client:
            request = client.return_value.json
            request.side_effect = [[{"CreatedBy": command}, {"CreatedBy": "base step"}], [],
                                   [None], DockerError(404, "image not found")]
            docker = Docker()
            self.assertEqual(docker.image_creation_command(image_id), command)
            for _ in range(3):
                self.assertIsNone(docker.image_creation_command(image_id))
        self.assertEqual(request.call_args_list, [mock.call("GET", "/images/sha256%3A" + "e" * 64 + "/history")] * 4)

    def test_recovery_distinguishes_failed_queries_from_an_empty_image_inventory(self):
        with mock.patch("progon_server.docker.DockerClient") as client:
            request = client.return_value.json
            docker = Docker()
            for failure, code in ((OSError("socket timed out"), "docker_unavailable"),
                                  (DockerError(404, "endpoint missing"), "docker_error")):
                with self.subTest(failure=failure):
                    request.side_effect = failure
                    with self.assertRaises(ProgonError) as caught:
                        docker.dangling_image_summaries("progon.grant")
                    self.assertEqual(caught.exception.code, code)
            request.side_effect = None
            request.return_value = {}
            with self.assertRaises(ProgonError) as caught:
                docker.dangling_image_summaries("progon.grant")
            self.assertEqual(caught.exception.code, "docker_error")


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
