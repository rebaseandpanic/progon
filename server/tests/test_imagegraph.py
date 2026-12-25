"""What a build reads once the ONBUILD triggers of its bases are unfolded (protocol §5 "Image folders"): the fixed
point of reachable stages, the chain of neighbour folders, triggers known from metadata only."""

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon_server import docker, dockerfile, imagegraph, imagestore
from progon_server.errors import ProgonError
from progon_server.imageresolve import FOUND, Answer, resolve

BASE = "example.com/team/base:1"
KEY = "a" * 64


def parse(text):
    return dockerfile.parse(text)


def names(found):
    return sorted(ref.name for ref in found.refs)


def no_triggers(_ref):
    return []


class RecordingRegistry:
    def __init__(self):
        self.calls = []

    def inspect(self, reference, stop=None):
        self.calls.append(reference)
        return Answer(FOUND, "sha256:" + "1" * 64, "sha256:" + "2" * 64)


class ReachTest(unittest.TestCase):
    TEXT = ("FROM alpine AS kid\nCOPY --from=nginx /n /n\n"
            "FROM golang AS unused\nCOPY --from=redis /r /r\n"
            "FROM %s\n" % BASE)
    TRIGGERS = ["COPY --from=kid /m /m", "COPY --from=busybox:1.36.1 /b /b"]

    def triggers(self, ref):
        return self.TRIGGERS if ref.name == "example.com/team/base:1" else []

    def test_a_stage_named_by_a_trigger_becomes_reachable_with_its_references(self):
        found = imagegraph.reach(parse(self.TEXT), self.triggers)
        self.assertEqual(found.stages, [0, 2])
        self.assertEqual(names(found), ["docker.io/library/alpine:latest", "docker.io/library/busybox:1.36.1",
                                        "docker.io/library/nginx:latest", BASE])
        self.assertEqual([(base.name, trigger) for base, trigger, _ in found.triggers],
                         [(BASE, trigger) for trigger in self.TRIGGERS])

    def test_without_the_triggers_the_base_is_pending_and_the_stage_unreached(self):
        found = imagegraph.reach(parse(self.TEXT), lambda _ref: None)
        self.assertEqual((found.stages, [ref.name for ref in found.pending], names(found)), ([2], [BASE], [BASE]))

    def test_an_unreachable_reference_never_reaches_the_registry(self):
        found = imagegraph.reach(parse(self.TEXT), self.triggers)
        registry = RecordingRegistry()
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, True)
        resolve(imagestore.Store(work, "daemon-1"), found.externals(), registry, 3600, 1_800_000_000.0)
        self.assertEqual(sorted(registry.calls), ["docker.io/library/alpine:latest", "docker.io/library/busybox:1.36.1",
                                                  "docker.io/library/nginx:latest", BASE])

    def test_an_earlier_stage_runs_its_onbuild_in_the_stages_built_on_it(self):
        text = ("FROM alpine AS base\nONBUILD COPY --from=tools /t /t\n"
                "FROM busybox AS tools\nFROM debian AS lost\nFROM base\n")
        found = imagegraph.reach(parse(text), no_triggers)
        self.assertEqual((found.stages, names(found)),
                         ([0, 1, 3], ["docker.io/library/alpine:latest", "docker.io/library/busybox:latest"]))

    def test_the_frontend_is_always_reached(self):
        found = imagegraph.reach(parse("# syntax=docker/dockerfile:1\nFROM scratch\n"), no_triggers)
        self.assertEqual(names(found), ["docker.io/docker/dockerfile:1"])

    def test_a_trigger_the_frontend_refuses_is_an_invalid_description_naming_the_base(self):
        with self.assertRaises(ProgonError) as caught:
            imagegraph.reach(parse("FROM %s\n" % BASE), lambda _ref: ["FROM alpine"])
        self.assertEqual((caught.exception.code, caught.exception.details["rule"], caught.exception.details["base"]),
                         ("image_build_invalid", "dockerfile_syntax", BASE))

    def test_a_trigger_that_closes_a_cycle_of_stages_is_refused(self):
        text = "FROM %s AS a\nFROM alpine AS b\nCOPY --from=a /x /x\n" % BASE
        with self.assertRaises(ProgonError) as caught:
            imagegraph.reach(parse(text), lambda ref: ["COPY --from=b /y /y"] if ref.name == BASE else [])
        self.assertEqual(caught.exception.details["rule"], "stage_cycle")


class ChainTest(unittest.TestCase):
    def run_chain(self, texts, final="app", triggers_of=lambda _folder, _ref: []):
        graphs = {name: parse(text) for name, text in texts.items()}
        order = []
        settled = imagegraph.chain(graphs, final, triggers_of, lambda folder, _reach: order.append(folder))
        return order, settled

    def refused(self, *args, **kwargs):
        with self.assertRaises(ProgonError) as caught:
            self.run_chain(*args, **kwargs)
        return caught.exception

    def test_neighbours_are_settled_before_the_folders_built_on_them(self):
        order, settled = self.run_chain({"app": "FROM progon.local/base\nCOPY --from=progon.local/tools /t /t\n",
                                         "base": "FROM alpine\n", "tools": "FROM busybox\n", "spare": "FROM debian\n"})
        self.assertEqual(order, ["base", "tools", "app"])
        self.assertEqual(sorted(settled), ["app", "base", "tools"])

    def test_a_trigger_naming_a_folder_not_sent_is_refused_with_base_trigger_and_folder(self):
        def triggers(_folder, ref):
            return ["COPY --from=progon.local/missing /m /m"] if ref.name == "base" else []

        error = self.refused({"app": "FROM progon.local/base\n", "base": "FROM alpine\n"}, triggers_of=triggers)
        self.assertEqual((error.code, error.details["rule"], error.details["folder"], error.details["base"],
                          error.details["trigger"]),
                         ("image_build_invalid", "folder_missing", "missing", "base",
                          "COPY --from=progon.local/missing /m /m"))

    def test_a_folder_named_directly_but_not_sent_is_refused_with_its_line(self):
        error = self.refused({"app": "FROM alpine\nCOPY --from=progon.local/gone /g /g\n"})
        self.assertEqual((error.details["rule"], error.details["folder"], error.details["line"]),
                         ("folder_missing", "gone", 2))

    def test_only_folders_reached_from_the_final_stage_or_a_known_trigger_are_required(self):
        order, settled = self.run_chain({
            "app": ("FROM progon.local/absent AS unused\n"
                    "FROM scratch AS tools\nCOPY --from=progon.local/a /tool /tool\n"
                    "FROM scratch AS parent\nONBUILD COPY --from=tools /tool /tool\n"
                    "FROM parent\nCOPY --from=progon.local/b /data /data\n"),
            "a": "FROM progon.local/base\n", "b": "FROM progon.local/base\n", "base": "FROM scratch\n",
        })
        self.assertEqual(set(order), {"app", "a", "b", "base"})
        self.assertEqual(set(settled["app"].neighbours()), {"a", "b"})

    def test_a_folder_that_reaches_itself_is_refused(self):
        for texts in ({"app": "FROM progon.local/base\n", "base": "FROM progon.local/app\n"},
                      {"app": "FROM alpine\nCOPY --from=progon.local/app /a /a\n"}):
            with self.subTest(sorted(texts)):
                self.assertEqual(self.refused(texts).details["rule"], "chain_cycle")

    def test_the_chain_is_at_most_eight_folders_deep(self):
        def folders(depth):
            texts = {"f%d" % index: "FROM progon.local/f%d\n" % (index + 1) for index in range(1, depth)}
            texts["f%d" % depth] = "FROM alpine\n"
            return texts

        order, _ = self.run_chain(folders(8), final="f1")
        self.assertEqual(order, ["f%d" % index for index in range(8, 0, -1)])
        self.assertEqual(self.refused(folders(9), final="f1").details["rule"], "chain_depth")

    def test_a_folder_settled_through_a_short_path_counts_again_through_a_longer_one(self):
        def folders(intermediates):
            texts = {"app": "FROM progon.local/shared\nCOPY --from=progon.local/m1 /a /a\n",
                     "m%d" % intermediates: "FROM progon.local/shared\n", "shared": "FROM alpine\n"}
            texts.update({"m%d" % index: "FROM progon.local/m%d\n" % (index + 1) for index in range(1, intermediates)})
            return texts

        order, _ = self.run_chain(folders(6))  # app, m1..m6, shared: eight deep
        self.assertEqual(order[0], "shared")
        error = self.refused(folders(7))  # app, m1..m7, shared: nine deep, shared settled first from app directly
        self.assertEqual((error.details["rule"], error.details["folders"]),
                         ("chain_depth", ["app"] + ["m%d" % index for index in range(1, 8)] + ["shared"]))

    def test_triggers_known_once_a_neighbour_is_settled_are_unfolded(self):
        known = {}

        def triggers(folder, ref):
            return known.get(ref.name) if ref.kind == dockerfile.LOCAL else []

        graphs = {"app": parse("FROM alpine AS kid\nFROM progon.local/base\n"), "base": parse("FROM alpine\n")}

        def settle(folder, _reach):
            if folder == "base":
                known["base"] = ["COPY --from=kid /k /k"]  # its key is computed: its keymeta is known

        settled = imagegraph.chain(graphs, "app", triggers, settle)
        self.assertEqual((settled["app"].stages, settled["app"].pending), ([0, 1], []))


class WarmKeyTest(unittest.TestCase):
    """A neighbour's triggers come from the keymeta of its key: its image is never read."""

    def setUp(self):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, True)
        self.store = imagestore.Store(work, "daemon-1")
        self.triggers = ["COPY --from=busybox:1.36.1 /b /b", "RUN --mount=from=progon.local/tools,target=/t true"]
        self.store.write_keymeta(KEY, {"key": KEY, "config_digest": "sha256:" + "3" * 64, "onbuild": self.triggers})
        self.graphs = {"app": parse("FROM progon.local/base\n"), "base": parse("FROM alpine\n"),
                       "tools": parse("FROM debian\n")}

    def chain(self, triggers_of):
        settled = imagegraph.chain(self.graphs, "app", triggers_of, lambda _folder, _reach: None)
        return {folder: (found.stages, [ref.document() for ref in found.refs]) for folder, found in settled.items()}

    def test_a_warm_key_with_a_neighbour_trigger_is_recognized_without_the_ancestors_image(self):
        keys = {"base": KEY}
        refuse = mock.Mock(side_effect=AssertionError("an image was read"))
        with mock.patch.object(docker.Docker, "image_inspect", refuse), mock.patch.object(docker.Docker, "run", refuse):
            warm = self.chain(lambda _folder, ref: imagegraph.local_triggers(self.store, keys[ref.name])
                              if ref.kind == dockerfile.LOCAL and ref.name in keys else [])
        live = self.chain(lambda _folder, ref: self.triggers if ref.kind == dockerfile.LOCAL and ref.name == "base"
                          else [])
        self.assertEqual(warm, live)
        self.assertIn("tools", warm)
        self.assertIn("docker.io/library/busybox:1.36.1", [ref["name"] for ref in warm["app"][1]])

    def test_a_key_without_keymeta_has_unknown_triggers(self):
        self.assertIsNone(imagegraph.local_triggers(self.store, "b" * 64))


if __name__ == "__main__":
    unittest.main()
