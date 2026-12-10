"""The client's copy of the Dockerfile parser against the corpus progon-server's parser is held to: the same
Dockerfiles in `fixtures/dockerfile/` and the same expectations, so `progon check` classifies and refuses as the
server does."""

import json
import unittest
from pathlib import Path

from progon import dockerfile
from progon.dockerfile import DockerfileError

CORPUS = Path(__file__).resolve().parent / "fixtures" / "dockerfile"
EXPECTATIONS = json.loads((CORPUS / "expectations.json").read_text(encoding="utf-8"))


def parse(name):
    return dockerfile.parse((CORPUS / name).read_text(encoding="utf-8"))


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
            with self.subTest(name), self.assertRaises(DockerfileError) as caught:
                parse(name)
            self.assertEqual(caught.exception.code, "image_build_invalid")
            self.assertEqual({"rule": caught.exception.details["rule"], "line": caught.exception.details["line"]},
                             expected["refusal"])
            self.assert_explained(caught.exception)

    def assert_explained(self, error):
        """`progon check` prints the message as the refusal's explanation: there is one, whatever its wording."""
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
                    with self.assertRaises(DockerfileError) as caught:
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


if __name__ == "__main__":
    unittest.main()
