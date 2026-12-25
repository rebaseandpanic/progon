"""The syntactic graph of a project image's Dockerfile: every Dockerfile of the corpus
in `fixtures/dockerfile/` against its expectations, written from the Dockerfile frontend's rules."""

import json
import unittest
from pathlib import Path

from progon_server import dockerfile
from progon_server.errors import ProgonError

CORPUS = Path(__file__).resolve().parent / "fixtures" / "dockerfile"
EXPECTATIONS = json.loads((CORPUS / "expectations.json").read_text(encoding="utf-8"))


def parse(name):
    return dockerfile.parse((CORPUS / name).read_text(encoding="utf-8"))


class LabelKeysTest(unittest.TestCase):
    def test_the_keys_a_dockerfile_writes_out(self):
        cases = {
            "pairs": ("FROM a\nLABEL one=1 two=2\n", ["one", "two"]),
            "a quoted key, a value with spaces": ("FROM a\nLABEL \"a.b\"=\"x y=z\" c='d e'\n", ["a.b", "c"]),
            "an escaped character": ("FROM a\nlabel a\\.b=1\n", ["a.b"]),
            "a key and a value without =": ("FROM a\nLABEL one two three=3\n", ["one"]),
            "a continuation": ("FROM a\nLABEL one=1 \\\n  # why\n  two=2\n", ["one", "two"]),
            "the other escape": ("# escape=`\nFROM a\nLABEL one=1 `\n two=2\n", ["one", "two"]),
            "a trigger": ("FROM a\nONBUILD LABEL one=1\n", ["one"]),
            "a variable stays as written": ("FROM a\nARG K\nLABEL $K=1\n", ["$K"]),
            "no label": ("FROM a\nRUN echo LABEL one=1\n# LABEL two=2\n", []),
            "a heredoc's body": ("FROM a\nRUN <<EOF\nLABEL one=1\nEOF\n", []),
            "a text the builder refuses itself": ("FROM a\nLABEL one=1\nRUN <<EOF\n", []),
        }
        for name, (text, keys) in cases.items():
            with self.subTest(name):
                self.assertEqual(dockerfile.label_keys(text), keys)


class CorpusTest(unittest.TestCase):
    def test_every_dockerfile_of_the_corpus_has_an_expectation(self):
        self.assertEqual(sorted(path.name for path in CORPUS.glob("*.Dockerfile")), sorted(EXPECTATIONS["dockerfiles"]))

    def test_each_dockerfile_parses_to_its_stages_and_classified_references(self):
        for name, expected in EXPECTATIONS["dockerfiles"].items():
            if "refusal" in expected:
                continue
            with self.subTest(name):
                graph = parse(name)
                self.assertEqual(graph.document(), {"stages": expected["stages"], "refs": expected["refs"]})

    def test_each_refused_dockerfile_is_an_invalid_description_with_its_rule_and_line(self):
        for name, expected in EXPECTATIONS["dockerfiles"].items():
            if "refusal" not in expected:
                continue
            with self.subTest(name), self.assertRaises(ProgonError) as caught:
                parse(name)
            self.assertEqual(caught.exception.code, "image_build_invalid")
            self.assertEqual({"rule": caught.exception.details["rule"], "line": caught.exception.details["line"]},
                             expected["refusal"])
            self.assert_explained(caught.exception)

    def assert_explained(self, error):
        """The answer's message explains the refusal: there is one, whatever its wording."""
        self.assertIsInstance(error.message, str)
        self.assertTrue(error.message.strip())

    def test_crlf_line_ends_read_as_lf(self):
        text = "FROM alpine AS a\nFROM busybox\nCOPY --from=a /x /y\n"
        self.assertEqual(dockerfile.parse(text.replace("\n", "\r\n")).document(), dockerfile.parse(text).document())

    def test_onbuild_triggers_are_read_against_the_stages_of_the_dockerfile_that_inherits_them(self):
        for case in EXPECTATIONS["triggers"]:
            with self.subTest(case["trigger"]):
                graph = parse(case["dockerfile"])
                if "refusal" in case:
                    with self.assertRaises(ProgonError) as caught:
                        dockerfile.parse_trigger(case["trigger"], graph, case["stage"])
                    self.assertEqual(caught.exception.code, "image_build_invalid")
                    self.assertEqual(caught.exception.details["rule"], case["refusal"]["rule"])
                    self.assertEqual(caught.exception.details["trigger"], case["trigger"])
                    self.assertIn("line", caught.exception.details)
                    self.assertIsNone(caught.exception.details["line"])  # a trigger has no line of the Dockerfile
                    self.assert_explained(caught.exception)
                else:
                    refs = dockerfile.parse_trigger(case["trigger"], graph, case["stage"])
                    self.assertEqual([ref.document() for ref in refs], case["refs"])


class ClassificationTest(unittest.TestCase):
    """The classes the rewrite of the builder's Dockerfile depends on."""

    def kinds(self, text):
        return [(ref.instruction, ref.kind, ref.target if ref.kind == dockerfile.STAGE else ref.name)
                for ref in dockerfile.parse(text).refs]

    def test_every_form_of_an_external_reference_is_listed(self):
        text = ("# syntax=docker/dockerfile:1\nFROM alpine\nCOPY --from=busybox /a /a\n"
                "RUN --mount=type=bind,from=debian:12,target=/d true\n")
        self.assertEqual(self.kinds(text), [
            ("syntax", "external", "docker.io/docker/dockerfile:1"),
            ("from", "external", "docker.io/library/alpine:latest"),
            ("copy", "external", "docker.io/library/busybox:latest"),
            ("mount", "external", "docker.io/library/debian:12"),
        ])

    def test_without_a_syntax_directive_no_frontend_is_listed(self):
        self.assertEqual(self.kinds("FROM alpine\n"), [("from", "external", "docker.io/library/alpine:latest")])

    def test_a_directive_after_a_comment_is_an_ordinary_comment(self):
        self.assertEqual(self.kinds("# hello\n# syntax=docker/dockerfile:1\nFROM alpine\n"),
                         [("from", "external", "docker.io/library/alpine:latest")])

    def test_a_stage_named_like_an_external_image_is_the_stage(self):
        text = "FROM alpine AS alpine\nFROM alpine\nCOPY --from=alpine /a /a\nRUN --mount=from=alpine,target=/m true\n"
        self.assertEqual(self.kinds(text), [
            ("from", "external", "docker.io/library/alpine:latest"),
            ("from", "stage", 0), ("copy", "stage", 0), ("mount", "stage", 0),
        ])

    def test_a_copy_index_names_the_stage_at_that_position(self):
        text = "FROM alpine AS a\nFROM busybox AS b\nFROM debian\nCOPY --from=0 /a /a\nCOPY --from=1 /b /b\n"
        self.assertEqual(self.kinds(text)[3:], [("copy", "stage", 0), ("copy", "stage", 1)])

    def test_a_copy_from_itself_is_refused(self):
        with self.assertRaises(ProgonError) as caught:
            dockerfile.parse("FROM alpine AS a\nCOPY --from=a /x /x\n")
        self.assertEqual((caught.exception.details["rule"], caught.exception.details["line"]), ("stage_cycle", 2))

    def test_a_quoted_copy_source_keeps_the_columns_of_its_text(self):
        ref = dockerfile.parse('FROM alpine\nCOPY --from="nginx:1" /a /a\n').refs[1]
        self.assertEqual((ref.name, ref.line, ref.start, ref.end), ("docker.io/library/nginx:1", 2, 13, 20))

    def test_a_platform_argument_resolves_to_the_only_platform(self):
        text = "ARG TARGETPLATFORM\nFROM --platform=$TARGETPLATFORM alpine AS a\nFROM --platform=${BUILDPLATFORM} a\n"
        self.assertEqual(self.kinds(text), [("from", "external", "docker.io/library/alpine:latest"),
                                            ("from", "stage", 0)])

    def test_a_reference_split_across_lines_is_classified_as_one_reference(self):
        graph = dockerfile.parse("FROM alpine\nCOPY --from=ngi\\\nnx /a /a\n")
        self.assertEqual([(ref.instruction, ref.name) for ref in graph.refs],
                         [("from", "docker.io/library/alpine:latest"), ("copy", "docker.io/library/nginx:latest")])

    def test_the_graph_survives_its_document(self):
        graph = parse("stages.Dockerfile")
        again = dockerfile.Graph.from_document(json.loads(json.dumps(graph.document())))
        self.assertEqual(again.document(), graph.document())


class ReferenceTest(unittest.TestCase):
    def test_references_are_normalized_as_the_builder_names_them(self):
        for text, normalized in (("alpine", "docker.io/library/alpine:latest"),
                                 ("library/alpine:3", "docker.io/library/alpine:3"),
                                 ("index.docker.io/team/app", "docker.io/team/app:latest"),
                                 ("localhost/app", "localhost/app:latest"),
                                 ("localhost:5000/app:v2", "localhost:5000/app:v2"),
                                 ("ghcr.io/org/tool@sha256:" + "a" * 64, "ghcr.io/org/tool@sha256:" + "a" * 64),
                                 ("alpine:3@sha256:" + "b" * 64, "docker.io/library/alpine:3@sha256:" + "b" * 64)):
            with self.subTest(text):
                self.assertEqual(dockerfile.normalize_reference(text), normalized)

    def test_what_is_no_reference_is_refused(self):
        for text in ("", "Alpine", "alpine::1", "alpine@sha256:12", "a//b", "-alpine"):
            with self.subTest(text), self.assertRaises(ValueError):
                dockerfile.normalize_reference(text)


if __name__ == "__main__":
    unittest.main()
