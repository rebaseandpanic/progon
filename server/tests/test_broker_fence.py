"""The end-of-run fence: close ACK, wait, verified, uncertainty, and what a closed fence refuses."""

import json
import socket
import threading
import unittest

from progon_server.broker import fence
from progon_server.broker.errors import BrokerError
from progon_server.broker.policy import Broker, request_class
from progon_server.broker.serve import BrokerServer
from tests.broker_fakes import GID, PREFIX, RUNNER_IMAGE, FakeDocker, make_root, own_labels, remove_root, write_grant
from tests.test_broker_policy import PolicyCase


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 0.5
        return self.now


class FenceTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        self.fence = fence.Fence(self.root, GID, clock=Clock())

    def refusal(self, call):
        with self.assertRaises(BrokerError) as caught:
            call()
        return caught.exception.code

    def test_close_is_atomic_idempotent_and_waits_for_nothing(self):
        token = self.fence.enter(fence.COUNTED, "POST /build")
        first = self.fence.close("r1")
        self.assertEqual(first["in_flight"], 1)
        self.assertEqual(self.fence.close("r2")["closed_at"], first["closed_at"])
        self.assertEqual(self.fence.snapshot()["runner_id"], "r1")
        self.fence.leave(token)

    def test_requests_that_create_effects_are_refused_after_the_close_and_others_pass(self):
        before = self.fence.enter(fence.CLOSES, "POST /containers/create")
        self.fence.close("r")
        self.assertEqual(self.refusal(lambda: self.fence.enter(fence.CLOSES, "POST /build")), "admission_closed")
        self.assertIsNotNone(self.fence.enter(fence.COUNTED, "DELETE /containers/x"))
        self.assertIsNone(self.fence.enter(fence.READ, "GET /containers/json"))
        self.assertIsNone(self.fence.enter(fence.CONTROL, "POST /progon/quiesce/wait"))
        self.assertEqual(self.fence.snapshot()["in_flight"], 2)  # the one admitted before the close stays counted
        self.fence.leave(before)

    def test_wait_needs_the_close_and_ends_when_nothing_is_in_flight(self):
        self.assertEqual(self.refusal(lambda: self.fence.wait(5, lambda: [])), "not_closed")
        self.fence.close("r")
        self.assertIn("waited_ok_at", self.fence.wait(5, lambda: ["succeeded", "failed"]))

    def test_wait_times_out_on_a_request_or_a_job_in_flight_and_on_unknown(self):
        token = self.fence.enter(fence.COUNTED, "POST /build")
        self.fence.close("r")
        self.assertEqual(self.refusal(lambda: self.fence.wait(2, lambda: [])), "quiesce_timeout")
        self.fence.leave(token)
        self.assertEqual(self.refusal(lambda: self.fence.wait(2, lambda: ["running"])), "quiesce_timeout")
        self.assertEqual(self.refusal(lambda: self.fence.wait(2, lambda: ["unknown"])), "quiesce_unknown")

    def test_an_unclassified_outcome_refuses_wait_and_verified_for_the_rest_of_the_run(self):
        token = self.fence.enter(fence.COUNTED, "POST /containers/x/stop")
        self.fence.leave(token, "relay ended: client_disconnected")
        self.fence.close("r")
        self.assertEqual(self.refusal(lambda: self.fence.wait(2, lambda: [])), "fence_uncertain")
        self.assertEqual(self.refusal(lambda: self.fence.verify(lambda: [], lambda: (True, []))), "fence_uncertain")

    def test_a_restart_with_requests_in_flight_is_uncertain(self):
        self.fence.enter(fence.COUNTED, "POST /build")  # journal written; the broker dies here
        restarted = fence.Fence(self.root, GID, clock=Clock())
        restarted.close("r")
        self.assertEqual(self.refusal(lambda: restarted.wait(2, lambda: [])), "fence_uncertain")

    def test_a_restart_keeps_the_close_and_a_clean_restart_is_not_uncertain(self):
        self.fence.close("r")
        restarted = fence.Fence(self.root, GID, clock=Clock())
        self.assertTrue(restarted.snapshot()["closed_at"])
        self.assertIsNone(restarted.snapshot()["uncertain"])

    def test_verified_checks_the_current_state(self):
        self.fence.close("r")
        self.assertEqual(self.refusal(lambda: self.fence.verify(lambda: [], lambda: (True, []))), "not_waited")
        self.fence.wait(2, lambda: [])
        self.assertEqual(self.refusal(lambda: self.fence.verify(lambda: ["running"], lambda: (True, []))),
                         "quiesce_timeout")
        self.assertEqual(self.refusal(lambda: self.fence.verify(lambda: [], lambda: (False, []))), "runner_changed")
        self.assertEqual(self.refusal(lambda: self.fence.verify(lambda: [], lambda: (True, [{"id": "c"}]))),
                         "containers_remain")
        self.assertIn("verified_at", self.fence.verify(lambda: [], lambda: (True, [])))


class RequestClassTest(unittest.TestCase):
    def test_the_requests_that_create_effects_are_the_ones_the_close_refuses(self):
        for method, route in (("POST", "/containers/create"), ("POST", "/containers/x/start"),
                              ("POST", "/containers/x/restart"), ("POST", "/containers/x/exec"),
                              ("POST", "/exec/e/start"), ("POST", "/images/create"), ("POST", "/build"),
                              ("POST", "/commit"), ("POST", "/networks/create"), ("POST", "/networks/n/connect"),
                              ("POST", "/volumes/create")):
            with self.subTest(route):
                self.assertEqual(request_class(method, route), fence.CLOSES)

    def test_removals_and_stops_are_counted_reads_and_the_quiesce_calls_are_not(self):
        for method, route in (("DELETE", "/containers/x"), ("POST", "/containers/x/stop"),
                              ("POST", "/containers/x/kill"), ("DELETE", "/images/x"), ("POST", "/networks/n/disconnect")):
            with self.subTest(route):
                self.assertEqual(request_class(method, route), fence.COUNTED)
        for method, route in (("GET", "/containers/json"), ("GET", "/images/get"), ("POST", "/containers/x/wait"),
                              ("POST", "/containers/x/attach"), ("GET", "/_ping")):
            with self.subTest(route):
                self.assertEqual(request_class(method, route), fence.READ)
        for method, route in (("POST", "/progon/quiesce/close"), ("POST", "/progon/quiesce/wait"),
                              ("POST", "/progon/quiesce/verified"), ("GET", "/progon/quiesce/status")):
            with self.subTest(route):
                self.assertEqual(request_class(method, route), fence.CONTROL)


class QuiesceCallsTest(PolicyCase):
    def setUp(self):
        super().setUp()
        self.runner = self.docker.add_container(PREFIX + "run", dict(own_labels(), **{"progon.role": "run"}))
        write_grant(self.root, run_container=self.runner)

    def call(self, method, action, query=""):
        return self.handle(method, "/progon/quiesce/%s%s" % (action, query))

    def test_the_whole_sequence_with_only_the_protected_runner_left(self):
        self.assertEqual(self.call("GET", "status").body["containers"], {"runner_ok": True, "others": 0, "others_running": 0})
        self.assertEqual(self.refusal_of("POST", "wait"), "not_closed")
        self.call("POST", "close")
        self.assertIn("waited_ok_at", self.call("POST", "wait", "?timeout=2").body)
        self.assertIn("verified_at", self.call("POST", "verified").body)

    def test_verified_refuses_while_another_container_of_the_grant_exists(self):
        self.docker.add_container(PREFIX + "db", own_labels())
        self.call("POST", "close")
        self.call("POST", "wait", "?timeout=2")
        error = self.refused("POST", "/progon/quiesce/verified")
        self.assertEqual(error.code, "containers_remain")
        self.assertEqual(error.details["total"], 1)

    def refusal_of(self, method, action):
        return self.refused(method, "/progon/quiesce/" + action).code


class ClosedBrokerOverTheSocketTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        self.docker = FakeDocker()
        self.docker.add_network(PREFIX + "net", own_labels())
        broker = Broker(self.root, GID, self.docker, port_listening=lambda port, proto: False, host_routes=lambda: [])
        self.path = str(self.root / "proxies" / GID / "docker.sock")
        self.server = BrokerServer(self.path, broker, str(self.root / "daemon.sock"))
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def exchange(self, method, target, body=b""):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(self.path)
        sock.sendall(b"%s %s HTTP/1.1\r\nHost: docker\r\nContent-Length: %d\r\n\r\n%s"
                     % (method.encode(), target.encode(), len(body), body))
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
        sock.close()
        head, _, payload = data.partition(b"\r\n\r\n")
        return int(head.split(b" ")[1]), json.loads(payload) if payload.startswith(b"{") or payload.startswith(b"[") else payload

    def test_after_the_close_a_create_is_refused_and_a_read_is_not(self):
        body = json.dumps({"Image": RUNNER_IMAGE}).encode()
        self.assertEqual(self.exchange("POST", "/containers/create?name=a", body)[0], 201)
        self.assertEqual(self.exchange("POST", "/progon/quiesce/close")[0], 200)
        status, payload = self.exchange("POST", "/containers/create?name=b", body)
        self.assertEqual((status, payload["code"]), (403, "admission_closed"))
        self.assertEqual(self.exchange("GET", "/containers/json")[0], 200)
        self.assertEqual(self.exchange("GET", "/progon/quiesce/status")[1]["in_flight"], 0)


class QuiesceShimTest(ClosedBrokerOverTheSocketTest):
    """The runner-side command, over the real socket: output, exit codes and what no answer means."""

    def run_shim(self, *args):
        import io
        import os
        from unittest import mock

        from progon_server.broker import transport
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "unix://" + self.path}):
            code = transport.quiesce(list(args), out=out, err=err)
        return code, out.getvalue(), err.getvalue()

    def test_the_sequence_exits_zero_with_json_and_a_refusal_exits_one_with_its_code(self):
        code, _, err = self.run_shim("wait", "--timeout", "2")
        self.assertEqual(code, 1)
        self.assertIn("not_closed", err)
        code, out, _ = self.run_shim("close")
        self.assertEqual((code, "closed_at" in json.loads(out)), (0, True))
        self.assertEqual(self.run_shim("wait", "--timeout", "2")[0], 0)

    def test_a_broker_that_does_not_answer_is_a_failure(self):
        self.server.shutdown()
        self.server.server_close()
        code, _, err = self.run_shim("close")
        self.assertEqual(code, 1)
        self.assertIn("no answer", err)

    def test_bad_arguments_exit_two(self):
        self.assertEqual(self.run_shim("wait", "--soon")[0], 2)
        self.assertEqual(self.run_shim("open")[0], 2)


if __name__ == "__main__":
    unittest.main()
