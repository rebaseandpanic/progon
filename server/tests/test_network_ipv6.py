"""`run_network_ipv6` (protocol §2, §3): grant networks with IPv6 on a host with an IPv6 default route, the feature
`network_ipv6` of acquire, PROGON_NETWORK_IPV6 in the run container, and a host without a route left as it was."""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from progon_server import admission, config
from progon_server.errors import ProgonError
from tests.support import SERVER_TOML, Site

IPV6_TOML = SERVER_TOML.replace("[reserve]", "run_network_ipv6 = true\n\n[reserve]")
ENV = "PROGON_NETWORK_IPV6=1"


def env_of(arguments):
    return [arguments[i + 1] for i, flag in enumerate(arguments[:-1]) if flag == "--env"]


class ConfigTest(unittest.TestCase):
    def test_off_by_default_and_a_boolean_only(self):
        import tomllib
        self.assertFalse(config.parse(tomllib.loads(SERVER_TOML)).run_network_ipv6)
        self.assertTrue(config.parse(tomllib.loads(IPV6_TOML)).run_network_ipv6)
        with self.assertRaises(ProgonError) as caught:
            config.parse(tomllib.loads(SERVER_TOML.replace("[reserve]", 'run_network_ipv6 = "yes"\n[reserve]')))
        self.assertEqual((caught.exception.code, caught.exception.details["key"]),
                         ("config_invalid", "run_network_ipv6"))


class NetworkTest(unittest.TestCase):
    def networks(self, site):
        return list(site.docker.networks.values())

    def test_on_with_a_route_the_network_has_ipv6_and_the_run_is_told(self):
        site = Site(self, IPV6_TOML)
        grant = site.grant()
        self.assertIn("network_ipv6", grant["features"])
        site.ok(site.start(grant, network="grant"))
        (network,) = self.networks(site)
        self.assertTrue(network["EnableIPv6"])
        self.assertIn(ENV, env_of(site.docker.created[0]))
        self.assertEqual(site.ok(site.call("status", "--owner", "alice"))["network_ipv6"], "on")

    def test_off_the_network_is_ipv4_only_and_nothing_is_named(self):
        site = Site(self)
        grant = site.grant()
        self.assertNotIn("network_ipv6", grant["features"])
        site.ok(site.start(grant, network="grant"))
        (network,) = self.networks(site)
        self.assertFalse(network["EnableIPv6"])
        self.assertNotIn(ENV, env_of(site.docker.created[0]))
        self.assertEqual(site.ok(site.call("status", "--owner", "alice"))["network_ipv6"], "off")

    def test_on_without_a_route_the_run_goes_on_ipv4_only_and_says_why(self):
        site = Site(self, IPV6_TOML)
        site.ipv6_route = False
        grant = site.grant()
        self.assertNotIn("network_ipv6", grant["features"])
        site.ok(site.start(grant, network="grant"))
        (network,) = self.networks(site)
        self.assertFalse(network["EnableIPv6"])
        self.assertNotIn(ENV, env_of(site.docker.created[0]))
        self.assertIn("network_ipv6_unavailable", [e["kind"] for e in site.stored(grant)["events"]])
        self.assertEqual(site.ok(site.call("status", "--owner", "alice"))["network_ipv6"], "unavailable")

    def test_a_network_an_earlier_start_made_tells_ipv6_only_while_the_route_is_there(self):
        from progon_server import store
        for route, told in ((True, True), (False, False)):
            with self.subTest(route=route):
                site = Site(self, IPV6_TOML)
                grant = site.grant()
                # the network of a start that failed after making it (phase 1), then the route went away
                site.docker.create_network(store.network_name(grant["grant_id"]), {
                    "progon.grant": grant["grant_id"], "progon.owner": "alice"}, ipv6=True)
                site.ipv6_route = route
                site.ok(site.start(grant, network="grant"))
                self.assertEqual(len(self.networks(site)), 1)
                self.assertEqual(ENV in env_of(site.docker.created[0]), told)
                events = [e["kind"] for e in site.stored(grant)["events"]]
                self.assertEqual("network_ipv6_unavailable" in events, not told)

    def test_a_container_made_with_ipv6_is_started_as_made_after_the_route_went_away(self):
        # the first start made the container with IPv6 and lost its answer; the route went away before the next:
        # that start takes the same container, and the grant and its log say what the container was told
        from progon_server.errors import ProgonError
        site = Site(self, IPV6_TOML)
        grant = site.grant()
        made = site.docker.create_run_container
        lost = []

        def create_then_lose_the_answer(args):
            lost.append(made(args))
            site.docker.create_run_container = made
            raise ProgonError("docker_unavailable", "the daemon's socket closed before the answer")
        site.docker.create_run_container = create_then_lose_the_answer
        self.assertEqual(site.start(grant, network="grant")[0], 12)
        site.ipv6_route = False
        result = site.ok(site.start(grant, network="grant"))
        self.assertEqual((result["container_id"], result["replayed"], len(site.docker.created)), (lost[0], True, 1))
        self.assertIn(ENV, site.docker.containers[lost[0]]["Config"]["Env"])  # what the container runs with
        stored = site.stored(grant)
        self.assertIs(stored["network_ipv6"], True)
        messages = [e["message"] for e in stored["events"] if e["kind"] == "network_ipv6_unavailable"]
        self.assertEqual(len(messages), 1)
        self.assertIn("is told IPv6", messages[0])
        self.assertNotIn("not told", messages[0])

    def test_a_replayed_acquire_names_each_feature_on_its_own(self):
        for toml, route, ipv6 in ((IPV6_TOML, True, True), (IPV6_TOML, False, False), (SERVER_TOML, True, False)):
            with self.subTest(ipv6_key=toml is IPV6_TOML, route=route):
                site = Site(self, toml)
                site.ipv6_route = route
                first = site.grant()
                replay = site.grant()
                self.assertTrue(replay["replayed"])
                for document in (first, replay):
                    self.assertIn("token_stdin", document["features"])
                    self.assertEqual("network_ipv6" in document["features"], ipv6)

    def test_a_run_without_the_network_is_not_told(self):
        site = Site(self, IPV6_TOML)
        grant = site.grant()
        site.ok(site.start(grant))
        self.assertEqual(self.networks(site), [])
        self.assertNotIn(ENV, env_of(site.docker.created[0]))

    def test_the_variable_is_the_server_s(self):
        site = Site(self, IPV6_TOML)
        code, document, _ = site.start(site.grant(), environment={"PROGON_NETWORK_IPV6": "1"})
        self.assertEqual((code, document["error"]["code"]), (2, "invalid_spec"))


class RealDockerTest(unittest.TestCase):
    """The real Docker adapter at the process boundary: a stand-in `docker` records the argv it was run with."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="pr-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.directory)
        self.binary = self.directory / "docker"
        self.binary.write_text('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done > "${0%/*}/argv"\n'
                               "printf 'n1\\n'\n")
        self.binary.chmod(0o755)

    def argv(self, ipv6):
        from progon_server import docker
        ident = docker.Docker(str(self.binary)).create_network("pg-g1-net", {"progon.grant": "g1"}, ipv6=ipv6)
        self.assertEqual(ident, "n1")
        return (self.directory / "argv").read_text().splitlines()

    def test_on_asks_docker_for_ipv6_and_off_for_the_default_network(self):
        self.assertEqual(self.argv(True), ["network", "create", "--ipv6", "--label", "progon.grant=g1", "pg-g1-net"])
        self.assertEqual(self.argv(False), ["network", "create", "--label", "progon.grant=g1", "pg-g1-net"])


class RouteTest(unittest.TestCase):
    HEADER = ""
    ZERO = "0" * 32

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="pr-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.directory)

    def route(self, *lines):
        path = self.directory / "ipv6_route"
        path.write_text("".join(line + "\n" for line in lines))
        return admission.ipv6_default_route(str(path))

    def line(self, flags, device, destination=None, prefix="00"):
        return "%s %s %s 00 %s 00000400 00000001 00000000 %s %8s" % (
            destination or self.ZERO, prefix, self.ZERO, "fe800000000000000000000000000001", flags, device)

    def test_a_default_route_through_a_device(self):
        self.assertTrue(self.route(self.line("00400003", "eth0"), self.line("00200200", "lo")))

    def test_only_the_kernel_s_reject_routes_on_lo(self):
        self.assertFalse(self.route(self.line("00200200", "lo"), self.line("00200200", "lo")))

    def test_a_reject_or_down_default_route_or_another_prefix_does_not_count(self):
        self.assertFalse(self.route(self.line("00000201", "eth0")))
        self.assertFalse(self.route(self.line("00000002", "eth0")))
        self.assertFalse(self.route(self.line("00000001", "eth0", destination="20010db8" + "0" * 24, prefix="20")))

    def test_no_file_no_route(self):
        self.assertFalse(admission.ipv6_default_route(str(self.directory / "none")))


if __name__ == "__main__":
    unittest.main()
