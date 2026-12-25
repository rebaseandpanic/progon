"""What a folder's builder is given (protocol §5 "Image folders"): the Dockerfile rewritten to synthetic context names
on the same lines, the contexts in the image store's layout, the trigger contexts, the source policy, and the
original references given back in what the builder prints."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from progon_server import dockerfile, imagegraph, imageinputs, imagestage
from tests.test_dockerfile import CORPUS, EXPECTATIONS

DIGEST = "sha256:" + "d" * 64


def inputs_of(text, triggers=None):
    """(graph, Inputs) of `text`: every external and neighbour reference has an image, a base's triggers are
    `triggers` {normalized base: [trigger]}."""
    graph = dockerfile.parse(text)
    reach = imagegraph.reach(graph, lambda ref: list((triggers or {}).get(ref.name, [])))
    names = {ref.name for ref in reach.refs if ref.kind != dockerfile.STAGE}
    digests = {name: "sha256:%064x" % (index + 1) for index, name in enumerate(sorted(names))}
    return graph, imageinputs.prepare(text, graph, reach, digests), digests


def parsed_corpus():
    for path in sorted(CORPUS.glob("*.Dockerfile")):
        if path.name.startswith("refuse-"):
            continue
        yield path.name, path.read_text(encoding="utf-8")


class RewriteTest(unittest.TestCase):
    def test_on_the_corpus_every_external_reference_is_synthetic_on_its_own_line_and_stages_stay(self):
        for name, text in parsed_corpus():
            with self.subTest(dockerfile=name):
                graph, inputs, _ = inputs_of(text)
                rewritten = dockerfile.parse(inputs.dockerfile)
                self.assertEqual(len(inputs.dockerfile.split("\n")), len(text.split("\n")))
                self.assertEqual([(stage.name, stage.line) for stage in rewritten.stages],
                                 [(stage.name, stage.line) for stage in graph.stages])
                stages = set(graph.stage_names())
                changed = set()
                self.assertEqual(len(rewritten.refs), len(graph.refs))
                for before, after in zip(graph.refs, rewritten.refs):
                    self.assertEqual((after.instruction, after.line), (before.instruction, before.line))
                    if before.kind == dockerfile.STAGE:
                        self.assertEqual((after.kind, after.target), (dockerfile.STAGE, before.target))
                        continue
                    changed.update(line for line, _, _ in before.spans or [(before.line, before.start, before.end)])
                    self.assertEqual(after.kind, dockerfile.EXTERNAL)
                    self.assertRegex(after.text, r"^progon\.invalid/x\d+$")
                    self.assertNotIn(after.text, stages)
                    self.assertEqual(inputs.originals[after.text], before.text or before.name)
                for number, (old, new) in enumerate(zip(text.split("\n"), inputs.dockerfile.split("\n")), 1):
                    if number not in changed:
                        self.assertEqual(new, old)

    def test_a_stage_named_as_an_external_image_stays_a_stage(self):
        text = ("FROM alpine AS alpine\nRUN echo stage\nFROM busybox AS busy\nFROM alpine\n"
                "COPY --from=0 /a /a\nCOPY --from=alpine /b /b\nCOPY --from=busy /c /c\nCOPY --from=nginx /d /d\n")
        _, inputs, digests = inputs_of(text)
        lines = inputs.dockerfile.split("\n")
        self.assertEqual(lines[0], "FROM progon.invalid/x0 AS alpine")
        self.assertEqual(lines[2], "FROM progon.invalid/x1 AS busy")
        self.assertEqual(lines[3:7], ["FROM alpine", "COPY --from=0 /a /a", "COPY --from=alpine /b /b",
                                      "COPY --from=busy /c /c"])
        self.assertEqual(lines[7], "COPY --from=progon.invalid/x2 /d /d")
        self.assertEqual(inputs.contexts, {"progon.invalid/x0": digests["docker.io/library/alpine:latest"],
                                           "progon.invalid/x1": digests["docker.io/library/busybox:latest"],
                                           "progon.invalid/x2": digests["docker.io/library/nginx:latest"]})
        self.assertNotIn("alpine", inputs.contexts)

    def test_the_syntax_directive_and_a_mount_are_rewritten(self):
        text = ("# syntax=docker/dockerfile:1\nFROM alpine:3.20\n"
                "RUN --mount=type=bind,from=debian:12,target=/d true\n")
        _, inputs, _ = inputs_of(text)
        self.assertEqual(inputs.dockerfile.split("\n")[:3], [
            "# syntax=progon.invalid/x0", "FROM progon.invalid/x1",
            "RUN --mount=type=bind,from=progon.invalid/x2,target=/d true"])

    def test_one_reference_written_twice_is_one_context(self):
        _, inputs, _ = inputs_of("FROM alpine:3.20 AS a\nFROM alpine:3.20\nCOPY --from=alpine:3.20 /x /x\n")
        self.assertEqual(len(inputs.contexts), 1)
        self.assertEqual(inputs.dockerfile.count("progon.invalid/x0"), 3)

    def test_contexts_are_layout_references_pinned_to_their_digest(self):
        _, inputs, digests = inputs_of("FROM progon.local/base\nCOPY --from=alpine:3.20 /x /x\n")
        self.assertEqual(inputs.options(), [
            "--opt", "context:progon.invalid/x0=oci-layout://store@" + digests["base"],
            "--opt", "context:progon.invalid/x1=oci-layout://store@" + digests["docker.io/library/alpine:3.20"]])

    def test_an_unreachable_reference_gets_no_context(self):
        _, inputs, _ = inputs_of("FROM debian AS unused\nFROM alpine\n")
        self.assertEqual(sorted(inputs.contexts), ["progon.invalid/x1"])


class TriggerTest(unittest.TestCase):
    def test_a_triggers_reference_is_a_context_named_as_written(self):
        triggers = {"docker.io/library/alpine:3.20": ["COPY --from=busybox:1.36.1 /bin/busybox /b"]}
        _, inputs, digests = inputs_of("FROM alpine:3.20\nRUN true\n", triggers)
        self.assertEqual(inputs.contexts["busybox:1.36.1"], digests["docker.io/library/busybox:1.36.1"])
        self.assertNotIn("docker.io/library/busybox:1.36.1", inputs.contexts)

    def test_a_triggers_reference_that_names_a_stage_gets_no_context(self):
        triggers = {"docker.io/library/alpine:3.20": ["COPY --from=busybox /b /b"]}
        _, inputs, _ = inputs_of("FROM debian:12 AS busybox\nRUN true\nFROM alpine:3.20\nRUN true\n", triggers)
        self.assertNotIn("busybox", inputs.contexts)
        _, alone, _ = inputs_of("FROM alpine:3.20\nRUN true\n", triggers)
        self.assertIn("busybox", alone.contexts)


class RestoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        text = "FROM alpine:3.20\n" + "".join("COPY --from=img%d /x /x\n" % index for index in range(11))
        _, self.inputs, _ = inputs_of(text)

    def test_what_the_builder_prints_names_the_original_references(self):
        printed = ("#2 [context progon.invalid/x0] load metadata for progon.invalid/x0@sha256:abc\n"
                   "#9 COPY --from=progon.invalid/x10 /x /x\nerror: progon.invalid/x1: not found\n")
        restored = self.inputs.restore(printed)
        self.assertNotIn("progon.invalid", restored)
        self.assertIn("[context alpine:3.20] load metadata for alpine:3.20@sha256:abc", restored)
        self.assertIn("COPY --from=img9 /x /x", restored)
        self.assertIn("error: img0: not found", restored)
        self.assertEqual(self.inputs.restore(printed.encode()), restored.encode())

    def test_the_log_its_tail_and_its_slices_carry_no_synthetic_name(self):
        log = imagestage.Log(self.dir, "app")
        for line in ("#1 FROM progon.invalid/x0\n", "#5 COPY --from=progon.invalid/x10 /x /x\n",
                     "error: failed to solve: progon.invalid/x3: denied\n"):
            log.write(self.inputs.restore(line.encode()))
        whole, size = log.read_view(0, 10 ** 6)
        self.assertNotIn(b"progon.invalid", whole)
        self.assertFalse(any("progon.invalid" in line for line in log.tail()))
        self.assertIn("error: failed to solve: img2: denied", log.tail())
        self.assertEqual(log.read_view(0, size)[0], whole)


class AttemptTest(unittest.TestCase):
    def test_the_rewritten_dockerfile_and_the_deny_policy_are_written_in_the_attempt(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, True)
        folder = directory / "folder"
        folder.mkdir()
        original = "FROM alpine:3.20\nRUN true\n"
        (folder / "Dockerfile").write_text(original)
        (folder / ".dockerignore").write_bytes(b"default.txt\n")
        (folder / "Dockerfile.dockerignore").write_bytes(b"specific.txt\r\n")
        _, inputs, _ = inputs_of(original)

        class Bound:
            path = directory / "store"
        written = imageinputs.write(Bound, "a" * 64, "attempt-1", inputs, folder)
        self.assertEqual(written["dockerfile_dir"], directory / "store" / "attempts" / ("a" * 64) / "attempt-1" / "df")
        self.assertEqual((written["dockerfile_dir"] / "Dockerfile").read_text(), inputs.dockerfile)
        self.assertEqual((written["dockerfile_dir"] / "Dockerfile.dockerignore").read_bytes(), b"specific.txt\r\n")
        self.assertEqual(json.loads(written["policy"].read_text()), {"rules": [
            {"action": "DENY", "selector": {"identifier": "docker-image://*", "matchType": "WILDCARD"}}]})
        self.assertEqual((folder / "Dockerfile").read_text(), original)


if __name__ == "__main__":
    unittest.main()
