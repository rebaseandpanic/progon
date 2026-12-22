"""The grant diagnostics digest, from a real progon-server export.

tests/fixtures/diagnostics/fixture-cleanup-refused.json is what progon-server
0.1.0 returned for a run with a Postgres fixture: the broker refused the Docker
CLI's first `create` (image not yet used by the grant, routine), a `wait` whose
caller had gone away (broker_error 503) and the fixture's removal at the end
(runner_protected 403).
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from progon.diagnostics import (benign_line, containers_lines, digest, digest_data, latest_lines, live_line,
                                refusal_text, refused_line)

FIXTURE = Path(__file__).parent / "fixtures" / "diagnostics" / "fixture-cleanup-refused.json"


def refusal(code, status, message="POST /containers/create: m", at="2026-11-16T11:52:02+00:00"):
    return {"at": at, "kind": "broker_refusal", "code": code, "http_status": status, "message": message}


class DigestTest(unittest.TestCase):
    def write(self, data):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / "d.json"
        path.write_text(json.dumps(data))
        return path

    def test_broker_refusals_are_counted_by_code_and_status_and_the_routine_ones_apart(self):
        info = digest(FIXTURE)
        self.assertEqual(info["refused"], 2)
        self.assertEqual(refused_line(info), "broker refused 2 request(s): broker_error 503 ×1, "
                                             "runner_protected 403 ×1")
        self.assertEqual(benign_line(info), "routine broker refusals (ping, client gone, not found): not_found 404 ×1")

    def test_the_servers_own_events_are_not_broker_refusals(self):
        # The core records its own refusals of progon's calls and cleanup failures with a code too.
        data = {"events": [{"at": "2026-11-16T11:52:02Z", "kind": "refused:start", "code": "budget_exceeded",
                            "http_status": None, "message": "m"},
                           {"at": "2026-11-16T11:52:03Z", "kind": "cleanup_failed", "code": "docker_error",
                            "http_status": None, "message": "m"}]}
        self.assertEqual(digest_data(data)["refused"], 0)

    def test_routine_refusals(self):
        events = [refusal("client_disconnected", 499), refusal("broker_error", 503, "HEAD /_ping: Request not completed"),
                  refusal("not_found", 404, "GET /networks/sample_default: No such network")]
        info = digest(self.write({"events": events}))
        self.assertIsNone(refused_line(info))
        self.assertEqual(benign_line(info), "routine broker refusals (ping, client gone, not found): "
                                            "broker_error 503 ×1, client_disconnected 499 ×1, not_found 404 ×1")
        # A refusal of another route that mentions the ping in its reason is not the ping.
        info = digest_data({"events": [refusal("broker_error", 503, "POST /containers/create: after /_ping")]})
        self.assertEqual(info["refused"], 1)

    def test_many_refusals_most_frequent_first_and_dropped_events_named(self):
        events = [refusal("docker_api_error", 409)] * 57 + [refusal("broker_error", 503),
                                                            {"at": "x", "kind": "exited", "code": None}]
        path = self.write({"events": events, "refusal_digest": {"groups": [], "dropped": True}})
        self.assertEqual(refused_line(digest(path)),
                         "broker refused 58 request(s): docker_api_error 409 ×57, broker_error 503 ×1 "
                         "(older diagnostic events were dropped)")
        self.assertEqual(containers_lines(digest(path)), [])

    def test_relay_connections_are_counted_apart_from_the_requests(self):
        # `relay_busy` as the server's protocol.md gives it: one event per burst, `details.refused` connections in it
        def burst(refused):
            return dict(refusal("relay_busy", None, "relay: connection(s) refused"),
                        details={"refused": refused, "wait_timeout": refused, "queue_full": 0, "no_socket": 0,
                                 "limit": 1024, "waiting_limit": 1024, "wait_seconds": 30, "ports": [32768]})
        bursts = [burst(300), burst(38), burst(2)]
        info = digest_data({"events": bursts})
        self.assertEqual(info["relay"], {"events": 3, "connections": 340})
        # what readers of report.json had stays: the events, by code
        self.assertEqual((info["refused"], info["by"]), (3, [["relay_busy", None, 3]]))
        self.assertEqual(refused_line(info), "broker refused 340 relay connection(s) in 3 relay_busy event(s)")
        self.assertEqual(live_line(info), "broker refused 340 relay connection(s) so far in 3 relay_busy event(s); "
                                          "last at 11:52:02 UTC")
        both = digest_data({"events": bursts + [refusal("broker_error", 503)] * 2})
        self.assertEqual(refused_line(both), "broker refused 2 request(s): broker_error 503 ×2; "
                                             "340 relay connection(s) in 3 relay_busy event(s)")
        self.assertEqual(live_line(both), "broker refused 2 request(s) so far: broker_error 503 ×2; "
                                          "340 relay connection(s) in 3 relay_busy event(s); last at 11:52:02 UTC")
        # with older events gone the sum is of those left
        cut = digest_data({"events": bursts, "refusal_digest": {"groups": [], "dropped": True}})
        self.assertEqual(refused_line(cut), "broker refused at least 340 relay connection(s) in 3 relay_busy event(s) "
                                            "(older diagnostic events were dropped)")
        self.assertIsNone(digest_data({"events": [refusal("broker_error", 503)]})["relay"])

    def test_a_relay_event_of_a_digest_without_the_connections_reads_as_before(self):
        # a run's report written by an older client
        self.assertEqual(refused_line({"refused": 3, "by": [["relay_busy", None, 3]], "dropped": False}),
                         "broker refused 3 request(s): relay_busy ×3")

    def test_container_states_of_a_real_broker_run(self):
        # progon-server's diagnostics of a go-pg run with a fixture and a `docker compose up` through the broker.
        info = digest(FIXTURE.parent / "broker-run-containers.json")
        self.assertEqual(containers_lines(info), [
            "containers of the grant, last recorded state: 3",
            "  progon--122206-729f-pg (postgres:16-alpine): running, removed",
            "  sample-probe-1 (postgres:16-alpine): exited 0, removed",
            "  run (golang:1.27.4-trixie): exited 1"])

    def test_container_states_one_line_each(self):
        containers = [{"container_id": "a", "name": "pg", "image": "postgres:17", "state": "exited", "exit_code": 137,
                       "oom_killed": True, "recorded_at": "t", "removed": True},
                      {"container_id": "b", "name": "web", "image": "nginx:1", "state": "running", "exit_code": None,
                       "oom_killed": False, "recorded_at": "t", "removed": False}]
        info = digest_data({"events": [], "containers": containers, "containers_dropped": True})
        self.assertEqual(info["containers"][0], {"name": "pg", "image": "postgres:17", "state": "exited",
                                                 "exit_code": 137, "oom_killed": True, "removed": True})
        self.assertEqual(containers_lines(info), ["containers of the grant, last recorded state: 2 (older ones were "
                                                  "dropped)", "  pg (postgres:17): exited 137, OOM-killed, removed",
                                                  "  web (nginx:1): running"])

    def test_live_line_counts_so_far_with_the_time_of_the_last_reported_refusal(self):
        info = digest_data(json.loads(FIXTURE.read_text()))
        self.assertEqual(info["last"], "2026-11-16T11:52:20+00:00")  # the 403; the routine 404 does not count
        self.assertEqual(live_line(info), "broker refused 2 request(s) so far: broker_error 503 ×1, "
                                          "runner_protected 403 ×1; last at 11:52:20 UTC")
        info["last"] = None
        self.assertEqual(live_line(info), "broker refused 2 request(s) so far: broker_error 503 ×1, "
                                          "runner_protected 403 ×1")
        self.assertIsNone(live_line({"refused": 0, "by": [], "dropped": False, "containers": []}))
        self.assertIsNone(live_line(None))

    def test_the_latest_refusal_is_found_across_time_stamp_forms(self):
        events = [refusal("a", 409, at="2026-11-16T11:52:20Z"), refusal("b", 409, at="2026-11-16T11:52:03+00:00")]
        self.assertEqual(digest_data({"events": events})["last"], "2026-11-16T11:52:20Z")

    def test_the_first_reported_refusal_is_the_earliest_one_that_is_not_routine(self):
        # The real export: the routine not_found comes first, then the 503 of the `wait`, then the 403.
        self.assertEqual(digest(FIXTURE)["first"], {
            "code": "broker_error", "http_status": 503, "at": "2026-11-16T11:52:02+00:00", "details": None,
            "message": "POST /containers/e643183ecf970df7be3379d72f5720bcadcb4fb661d5a35ca491287226c63d2e/wait: "
                       "Request not completed (BrokenPipeError); inspect state before retry"})
        events = [refusal("unsafe_hostconfig", 400, "POST /containers/create: HostConfig.Sysctls is forbidden",
                          at="2026-11-16T11:52:20Z"),
                  refusal("unsafe_network", 403, "POST /containers/create: Host networking is forbidden",
                          at="2026-11-16T11:52:03+00:00")]
        first = digest_data({"events": events})["first"]
        self.assertEqual(refusal_text(first), "broker refused unsafe_network 403: POST /containers/create: "
                                              "Host networking is forbidden")
        routine = [refusal("not_found", 404), refusal("broker_error", 503, "HEAD /_ping: m")]
        self.assertIsNone(digest_data({"events": routine})["first"])

    def test_the_latest_message_of_each_reported_code_is_named(self):
        # progon-server 0.5.5 records a failed `docker build` through the broker like this.
        build = ("POST /build: Image build failed: The command '/bin/sh -c exit 3' returned a non-zero code: 3")
        events = [refusal("image_build_failed", 503, "POST /build: Image build failed: older",
                          at="2026-11-16T11:52:02Z"),
                  refusal("unsafe_network", 403, "POST /containers/create: Host networking is forbidden",
                          at="2026-11-16T11:52:03Z"),
                  refusal("image_build_failed", 503, build, at="2026-11-16T11:52:09+00:00"),
                  refusal("not_found", 404, "GET /networks/x: No such network", at="2026-11-16T11:52:10Z")]
        self.assertEqual(latest_lines(digest_data({"events": events})), [
            "  image_build_failed 503, latest: " + build,
            "  unsafe_network 403, latest: POST /containers/create: Host networking is forbidden"])
        self.assertEqual(latest_lines(digest_data({"events": [refusal("x", None, "")]})), [])
        self.assertEqual(latest_lines({"refused": 1, "by": [["x", 400, 1]]}), [])  # a digest of an older client

    def test_a_refusals_details_are_named_after_its_message(self):
        # A server that keeps details records budget_exceeded with the grant's used, requested and limit CPU and memory.
        message = "POST /containers/create: The grant's containers would exceed its CPU or memory"
        budget = dict(refusal("budget_exceeded", 403, message),
                      details={"limit_cpu": 2.0, "limit_memory_bytes": 2147483648, "requested_cpu": 1.0,
                               "requested_memory_bytes": 536870912, "used_cpu": 1.5,
                               "used_memory_bytes": 1879048192})
        numbers = ("(limit_cpu=2.0, limit_memory_bytes=2147483648, requested_cpu=1.0, "
                   "requested_memory_bytes=536870912, used_cpu=1.5, used_memory_bytes=1879048192)")
        info = digest_data({"events": [budget]})
        self.assertEqual(refusal_text(info["first"]), "broker refused budget_exceeded 403: %s %s" % (message, numbers))
        self.assertEqual(latest_lines(info), ["  budget_exceeded 403, latest: %s %s" % (message, numbers)])
        # values that are not text are written as JSON
        names = dict(refusal("already_connected", 409, "POST /networks/n/connect: alias"),
                     details={"network": "n", "aliases": ["db", "cache"]})
        self.assertEqual(refusal_text(digest_data({"events": [names]})["first"]),
                         'broker refused already_connected 409: POST /networks/n/connect: alias '
                         '(network=n, aliases=["db","cache"])')

    def test_details_are_shown_on_one_line_that_utf_8_writes_and_kept_as_they_came(self):
        # An archive entry name with a line break, a tab and a byte that is not UTF-8, as the server's JSON carries it.
        raw = ('{"events": [{"at": "2026-11-16T11:52:02Z", "kind": "broker_refusal", "code": "unsafe_load_archive", '
               '"http_status": 400, "message": "POST /images/load: Unsafe image archive", '
               '"details": {"entry": "evil\\nname\\t\\udcff.tar", "rule\\r": "unknown_entry"}}]}')
        info = digest_data(json.loads(raw))
        expected = ("broker refused unsafe_load_archive 400: POST /images/load: Unsafe image archive "
                    "(entry=evil name .tar, rule=unknown_entry)")
        self.assertEqual(refusal_text(info["first"]), expected)
        self.assertEqual(latest_lines(info), ["  unsafe_load_archive 400, latest: POST /images/load: Unsafe image "
                                              "archive (entry=evil name .tar, rule=unknown_entry)"])
        self.assertEqual(info["first"]["details"], {"entry": "evil\nname\t\udcff.tar", "rule\r": "unknown_entry"})
        # a value that is not text is shown as JSON on one line as well
        listed = dict(refusal("already_connected", 409, "POST /networks/n/connect: alias"),
                      details={"aliases": ["db\n", "\udcff"]})
        self.assertEqual(refusal_text(digest_data({"events": [listed]})["first"]),
                         'broker refused already_connected 409: POST /networks/n/connect: alias '
                         '(aliases=["db\\n"," "])')

    def test_a_short_refusal_text_shortens_the_message_and_keeps_the_details(self):
        text = {"code": "budget_exceeded", "http_status": 403, "message": "POST /x: " + "m" * 40,
                "details": {"used_cpu": 1.5}}
        self.assertEqual(refusal_text(text, 60), "broker refused budget_exceeded 403: POST /... (used_cpu=1.5)")
        self.assertEqual(refusal_text(text, 200), refusal_text(text))  # within the limit: whole
        # no room for the message at all: it is left out, and the text is cut at the limit
        self.assertEqual(refusal_text(text, 40), "broker refused budget_exceeded 403 (used")

    def test_a_refusal_without_status_or_message_is_named_by_its_code(self):
        self.assertEqual(refusal_text({"code": "unsupported_endpoint", "http_status": None, "message": None}),
                         "broker refused unsupported_endpoint")

    def test_a_digest_from_the_last_live_read_says_so(self):
        info = dict(digest(FIXTURE), live=True)
        self.assertEqual(refused_line(info), "broker refused 2 request(s): broker_error 503 ×1, "
                                             "runner_protected 403 ×1 "
                                             "(as of the last read during the run; the release export is missing)")

    def test_no_file_or_no_refusal(self):
        self.assertIsNone(digest(Path("/nonexistent/diagnostics.json")))
        self.assertIsNone(digest_data(["not", "an", "object"]))
        self.assertIsNone(refused_line({"refused": 0, "by": [], "dropped": False, "containers": []}))


if __name__ == "__main__":
    unittest.main()
