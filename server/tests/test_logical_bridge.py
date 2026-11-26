"""Logical `bridge` (protocol §6).

Inside a grant the grant's default network stands in for Docker's `bridge` by name: tools that
call `/networks/bridge` or `--network bridge` land on the grant network; a container's networks list it once, under its own name,
and nothing else may be relabelled.
"""

import unittest

from progon_server.broker.policy import Broker, Request
from tests.broker_fakes import GID, PREFIX, FakeDocker, make_root, own_labels, remove_root


class LogicalBridgeTest(unittest.TestCase):
    def setUp(self):
        self.root = make_root()
        self.addCleanup(remove_root, self.root)
        self.docker = FakeDocker()
        self.grant_net = self.docker.add_network(PREFIX + "net", own_labels())
        self.broker = Broker(self.root, GID, self.docker, port_listening=lambda port, proto: False,
                             host_routes=lambda: [])

    def handle(self, method, target, body=b""):
        return self.broker.handle(Request(method, target, {}, body))

    def shown_networks(self, networks):
        """Networks of one container as the caller sees them, through inspect and through the list."""
        self.docker.add_container(PREFIX + "web", own_labels(), networks=networks)
        inspected = self.handle("GET", "/containers/web/json").body["NetworkSettings"]["Networks"]
        listed = self.handle("GET", "/containers/json?all=1").body[0]["NetworkSettings"]["Networks"]
        return {"inspect": inspected, "list": listed}

    def test_an_endpoint_on_the_grant_network_is_listed_once_under_its_name(self):
        networks = {PREFIX + "net": {"NetworkID": self.grant_net, "IPAddress": "10.211.0.4", "Gateway": "10.211.0.1"}}
        for view, shown in self.shown_networks(networks).items():
            with self.subTest(view):
                self.assertEqual(set(shown), {"net"})  # a `range` over the networks yields one address (progon-12)
                self.assertEqual(shown["net"]["IPAddress"], "10.211.0.4")

    def test_endpoint_on_another_network_is_not_relabelled(self):
        stand = self.docker.add_network(PREFIX + "stand", own_labels(), subnet="10.212.0.0/24", gateway="10.212.0.1")
        networks = {PREFIX + "stand": {"NetworkID": stand, "IPAddress": "10.212.0.3"}}
        for view, shown in self.shown_networks(networks).items():
            with self.subTest(view):
                self.assertEqual(set(shown), {"stand"})

    def test_a_real_bridge_endpoint_is_not_replaced(self):
        networks = {"bridge": {"NetworkID": "daemon-bridge", "IPAddress": "172.17.0.2"},
                    PREFIX + "net": {"NetworkID": self.grant_net, "IPAddress": "10.211.0.4"}}
        for view, shown in self.shown_networks(networks).items():
            with self.subTest(view):
                self.assertEqual(shown["bridge"]["IPAddress"], "172.17.0.2")

    def test_networks_bridge_is_the_grant_network(self):
        reply = self.handle("GET", "/v1.43/networks/bridge")
        self.assertEqual(reply.status, 200)
        self.assertEqual((reply.body["Id"], reply.body["Name"]), (self.grant_net, "bridge"))

    def test_connecting_to_bridge_joins_the_grant_network(self):
        cid = self.docker.add_container(PREFIX + "web", own_labels())
        self.handle("POST", "/networks/bridge/connect", b'{"Container": "web"}')
        sent = [(path, body) for method, path, body in self.docker.requests
                if method == "POST" and path.endswith("/connect")]
        self.assertEqual(sent, [(f"/networks/{self.grant_net}/connect", {"Container": cid, "EndpointConfig": {"Aliases": []}})])


if __name__ == "__main__":
    unittest.main()
