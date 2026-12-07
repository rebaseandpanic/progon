"""The run container created through the Engine API (docker.create_run_container): the request the docker CLI makes
of the same `docker create` arguments, sent to the daemon's socket, so the run's environment is on no command line."""

import http.server
import json
import os
import shutil
import socketserver
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from progon_server import docker
from progon_server.errors import ProgonError
from tests.support import Site

ARGS = ["--name", "pg-abc-run", "--label", "progon.grant=g1", "--label", "progon.role=run", "--cpus", "1.5",
        "--memory", "536870912", "--memory-swap", "536870912", "--pids-limit", "512", "--ulimit", "core=0:0",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "1001:1001", "--group-add", "988",
        "--network", "pg-abc-net", "--network-alias", "app", "--restart", "no", "--stop-signal", "SIGTERM",
        "--mount", "type=bind,src=/srv/runs/g1,dst=/work", "--mount", "type=bind,src=/srv/tools,dst=/t,readonly",
        "--workdir", "/work/repo", "--env", "HOME=/work/home", "--env", "SECRET=s3cr=t\nline 2",
        "python@sha256:" + "a" * 64, "sh", "/work/repo/.progon-run.sh"]


class CreateBodyTest(unittest.TestCase):
    def test_every_option_the_server_uses_becomes_its_api_field(self):
        name, body = docker.create_body(ARGS)
        self.assertEqual(name, "pg-abc-run")
        self.assertEqual(body, {
            "Labels": {"progon.grant": "g1", "progon.role": "run"}, "AttachStdout": True, "AttachStderr": True,
            "Env": ["HOME=/work/home", "SECRET=s3cr=t\nline 2"],
            "User": "1001:1001", "WorkingDir": "/work/repo", "StopSignal": "SIGTERM",
            "Image": "python@sha256:" + "a" * 64, "Cmd": ["sh", "/work/repo/.progon-run.sh"],
            "HostConfig": {
                # the empty lists `docker create` sends (an inspect of the CLI's container had them, the API's null)
                "BlkioDeviceReadBps": [], "BlkioDeviceReadIOps": [], "BlkioDeviceWriteBps": [],
                "BlkioDeviceWriteIOps": [], "BlkioWeightDevice": [], "Devices": [], "DnsOptions": [], "DnsSearch": [],
                "NanoCpus": 1_500_000_000, "Memory": 536870912, "MemorySwap": 536870912, "PidsLimit": 512,
                "Ulimits": [{"Name": "core", "Soft": 0, "Hard": 0}], "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"], "GroupAdd": ["988"], "NetworkMode": "pg-abc-net",
                "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
                "Mounts": [{"Type": "bind", "Source": "/srv/runs/g1", "Target": "/work", "ReadOnly": False},
                           {"Type": "bind", "Source": "/srv/tools", "Target": "/t", "ReadOnly": True}]},
            "NetworkingConfig": {"EndpointsConfig": {"pg-abc-net": {"Aliases": ["app"]}}}})

    def test_cpus_as_the_docker_cli_reads_them(self):
        for value, nano in (("1.5", 1_500_000_000), ("0.000000001", 1), ("2", 2_000_000_000), ("0.1", 100_000_000)):
            with self.subTest(value=value):
                self.assertEqual(docker.create_body(["--name", "x", "--cpus", value, "img"])[1]["HostConfig"]
                                 ["NanoCpus"], nano)
        for value in ("1.0000000001", "0.0000000005", "one"):  # more precise than a nanoCPU: refused, not rounded
            with self.subTest(value=value):
                with self.assertRaises(ProgonError):
                    docker.create_body(["--name", "x", "--cpus", value, "img"])

    def test_an_option_it_does_not_know_is_refused_never_dropped(self):
        for args in (["--privileged", "true", "--name", "x", "img"], ["--name", "x", "--restart", "always", "img"],
                     ["--name", "x", "--mount", "type=volume,src=v,dst=/v", "img"], ["--name", "x"], ["img"]):
            with self.subTest(args=args):
                with self.assertRaises(ProgonError) as caught:
                    docker.create_body(args)
                self.assertEqual(caught.exception.code, "internal_error")

    def test_the_server_s_own_run_arguments_translate(self):
        # the arguments `start` builds (broker, alias, environment) are all of the translator's
        site = Site(self)
        grant = site.grant()
        site.ok(site.start(grant, environment={"K": "V"}, network="grant", network_alias="app", broker=True))
        self.assertEqual(len(site.docker.created_through_api), 1)
        _, body = docker.create_body(site.docker.created_through_api[0])
        self.assertIn("K=V", body["Env"])
        self.assertEqual(body["HostConfig"]["CapDrop"], ["ALL"])


class _Daemon(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class EngineCreateTest(unittest.TestCase):
    """create_run_container against a stand-in daemon on a Unix socket."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="pe-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.directory)
        self.socket = str(self.directory / "d.sock")
        self.requests = []
        self.answer = (201, {"Id": "c" * 64, "Warnings": []})
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                test.requests.append((self.path, json.loads(self.rfile.read(length) or b"null")))
                status, value = test.answer
                data = b"" if value is None else json.dumps(value).encode()  # 204 and 304 carry no body
                self.send_response(status)
                if data:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = _Daemon(self.socket, Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_it_posts_the_request_and_runs_no_process(self):
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("no docker process")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("no docker process")):
            cid = docker.Docker().create_run_container(ARGS, socket_path=self.socket)
        self.assertEqual(cid, "c" * 64)
        (path, body), = self.requests
        self.assertEqual(path, "/containers/create?name=pg-abc-run")
        # what the daemon got, field by field, not the translation again
        self.assertEqual((body["Env"], body["Image"], body["Cmd"], body["User"]),
                         (["HOME=/work/home", "SECRET=s3cr=t\nline 2"], "python@sha256:" + "a" * 64,
                          ["sh", "/work/repo/.progon-run.sh"], "1001:1001"))
        host = body["HostConfig"]
        self.assertEqual((host["NanoCpus"], host["Memory"], host["NetworkMode"], host["CapDrop"], host["Devices"],
                          host["DnsSearch"], host["Mounts"][1]["ReadOnly"]),
                         (1_500_000_000, 536870912, "pg-abc-net", ["ALL"], [], [], True))

    def test_a_refusal_is_an_error_without_the_daemon_s_words(self):
        self.answer = (400, {"message": "invalid environment variable: SECRET=s3cr=t"})
        with self.assertRaises(ProgonError) as caught:
            docker.Docker().create_run_container(ARGS, socket_path=self.socket)
        self.assertEqual((caught.exception.code, caught.exception.details), ("docker_error",
                                                                              {"command": "create", "status": 400}))
        self.assertNotIn("s3cr", str(caught.exception))

    def test_no_daemon_is_a_clear_error_and_no_fallback_to_the_cli(self):
        missing = str(self.directory / "none.sock")
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("no fallback to the CLI")):
            with self.assertRaises(ProgonError) as caught:
                docker.Docker().create_run_container(ARGS, socket_path=missing)
        self.assertEqual(caught.exception.code, "docker_unavailable")
        self.assertIn(missing, caught.exception.message)

    def test_stop_says_whether_it_stopped_the_container_or_found_it_stopped(self):
        # 204: this request stopped it; 304: it had already stopped when the daemon took the request (`docker stop`
        # reports both as a success); anything else is an error. No docker process runs.
        cid = "c" * 64
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("no docker process")):
            for status, stopped in ((204, True), (304, False)):
                with self.subTest(status=status):
                    self.answer = (status, None)
                    self.assertIs(docker.Docker().stop(cid, 10, socket_path=self.socket), stopped)
            for status in (404, 500):
                with self.subTest(status=status):
                    self.answer = (status, {"message": "no such container"})
                    with self.assertRaises(ProgonError) as caught:
                        docker.Docker().stop(cid, 10, socket_path=self.socket)
                    self.assertEqual((caught.exception.code, caught.exception.details),
                                     ("docker_error", {"command": "stop", "status": status}))
        self.assertEqual({path for path, _ in self.requests}, {"/containers/%s/stop?t=10" % cid})

    def test_stop_without_a_daemon_is_a_clear_error(self):
        missing = str(self.directory / "none.sock")
        with self.assertRaises(ProgonError) as caught:
            docker.Docker().stop("c" * 64, 10, socket_path=missing)
        self.assertEqual(caught.exception.code, "docker_unavailable")


if __name__ == "__main__":
    unittest.main()
