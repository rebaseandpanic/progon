"""The key of a project image (protocol §5 "Image folders"): what is an input and what is not, compared as equal or
different keys of two inputs, never as a hash; keys along a chain of folders."""

import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon_server import docker, dockerfile, imagecontext, imagekey, imageresolve, imagestore
from progon_server.errors import ProgonError
from progon_server.imageresolve import Resolved

BUILDER = "sha256:" + "b" * 64
ALPINE = "docker.io/library/alpine:3.20"
BUSYBOX = "docker.io/library/busybox:latest"


def digest(char):
    return "sha256:" + char * 64


def sha(data):
    return hashlib.sha256(data).hexdigest()


def tree(files=None, directories=None):
    """The tree of a folder: Dockerfile, src/ (0755), src/a (0644) unless changed."""
    base = {"Dockerfile": (0o644, sha(b"FROM alpine\n")), "src/a": (0o644, sha(b"alpha"))}
    base.update(files or {})
    return imagecontext.tree_of({path: value for path, value in base.items() if value is not None},
                                dict({"src": 0o755}, **(directories or {})))


def key(**changes):
    inputs = dict(tree=tree(), builder=BUILDER, refs={ALPINE: digest("1"), BUSYBOX: digest("2")},
                  neighbours={"base": "c" * 64, "tools": "d" * 64})
    inputs.update(changes)
    return imagekey.key_of(**inputs)


class KeyInputsTest(unittest.TestCase):
    def test_a_changed_input_gives_another_key(self):
        for name, changed in (
                ("a byte", key(tree=tree({"src/a": (0o644, sha(b"alphA"))}))),
                ("a name", key(tree=tree({"src/a": None, "src/b": (0o644, sha(b"alpha"))}))),
                ("a file mode 0644 to 0600", key(tree=tree({"src/a": (0o600, sha(b"alpha"))}))),
                ("the mode of a directory that holds a file", key(tree=tree(directories={"src": 0o750}))),
                ("a file added", key(tree=tree({"src/new": (0o644, sha(b""))}))),
                ("a file removed", key(tree=tree({"src/a": None}))),
                ("a reference's digest", key(refs={ALPINE: digest("9"), BUSYBOX: digest("2")})),
                ("a reference more", key(refs={ALPINE: digest("1"), BUSYBOX: digest("2"), "x.io/y:1": digest("3")})),
                ("a neighbour's key", key(neighbours={"base": "e" * 64, "tools": "d" * 64})),
                ("the builder image", key(builder="sha256:" + "f" * 64)),
                ("the key format", key(format=imagekey.FORMAT + 1)),
                ("the platform", key(platform="linux/arm64"))):
            with self.subTest(name):
                self.assertNotEqual(changed, key())

    def test_what_is_no_input_keeps_the_key(self):
        # Times and owners are not in a tree at all; an empty directory is no record of it.
        for name, same in (("an empty directory's mode", key(tree=tree(directories={"empty": 0o700}))),
                           ("the order the inputs are given in", key(refs={BUSYBOX: digest("2"), ALPINE: digest("1")},
                                                                     neighbours={"tools": "d" * 64,
                                                                                 "base": "c" * 64}))):
            with self.subTest(name):
                self.assertEqual(same, key())

    def test_swapped_assignments_of_the_same_values_give_another_key(self):
        self.assertNotEqual(key(refs={ALPINE: digest("2"), BUSYBOX: digest("1")}), key())
        self.assertNotEqual(key(neighbours={"base": "d" * 64, "tools": "c" * 64}), key())

    def test_a_key_is_64_hex_digits(self):
        self.assertTrue(imagestore.valid_key(key()))


class Resolver:
    """resolve_refs of the chain: every reference has a digest; its config read unless listed in `unread`."""

    def __init__(self, digests, onbuild=None, unread=()):
        self.digests, self.onbuild, self.unread, self.calls = digests, dict(onbuild or {}), set(unread), []

    def __call__(self, names):
        self.calls.extend(names)
        return {name: Resolved(name, self.digests[name], None if name in self.unread else digest("c"),
                               None if name in self.unread else self.onbuild.get(name, []), True)
                for name in names}


class ChainKeysTest(unittest.TestCase):
    def setUp(self):
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, True)
        self.store = imagestore.Store(work, "daemon-1")
        self.texts = {"app": "FROM progon.local/base\nCOPY --from=busybox /b /b\n",
                      "base": "FROM alpine:3.20\nONBUILD COPY --from=progon.local/tools /t /t\n",
                      "tools": "FROM debian:12\n"}
        self.trees = {name: tree({"Dockerfile": (0o644, sha(text.encode()))}) for name, text in self.texts.items()}
        self.digests = {ALPINE: digest("1"), BUSYBOX: digest("2"), "docker.io/library/debian:12": digest("3")}

    def keys(self, texts=None, trees=None, digests=None, resolver=None):
        graphs = {name: dockerfile.parse(text) for name, text in (texts or self.texts).items()}
        resolver = resolver or Resolver(digests or self.digests)
        keyed = imagekey.chain_keys(graphs, trees or self.trees, "app", BUILDER, resolver, self.store)
        return {name: item.key for name, item in keyed.items()}

    def test_every_folder_of_the_chain_gets_a_key_from_the_bottom_up(self):
        keys = self.keys()
        self.assertEqual(sorted(keys), ["app", "base", "tools"])
        self.assertTrue(all(imagestore.valid_key(value) for value in keys.values()))

    def test_an_edit_of_the_parent_changes_parent_and_child_and_an_edit_of_the_child_only_the_child(self):
        before = self.keys()
        parent = self.keys(trees=dict(self.trees, base=tree({"src/a": (0o644, sha(b"changed"))})))
        child = self.keys(trees=dict(self.trees, app=tree({"src/a": (0o644, sha(b"changed"))})))
        self.assertEqual([parent[name] != before[name] for name in ("tools", "base", "app")], [False, True, True])
        self.assertEqual([child[name] != before[name] for name in ("tools", "base", "app")], [False, False, True])

    def test_a_neighbour_reached_only_through_a_trigger_is_an_input_of_the_child(self):
        before = self.keys()
        after = self.keys(trees=dict(self.trees, tools=tree({"src/a": (0o644, sha(b"changed"))})))
        self.assertEqual([after[name] != before[name] for name in ("tools", "base", "app")], [True, False, True])

    def test_a_moved_tag_changes_the_keys_that_reach_it(self):
        before = self.keys()
        after = self.keys(digests=dict(self.digests, **{"docker.io/library/debian:12": digest("9")}))
        self.assertEqual([after[name] != before[name] for name in ("tools", "base", "app")], [True, False, True])

    def test_one_folder_in_two_projects_has_one_key(self):
        alone = self.keys(texts={"app": self.texts["tools"]}, trees={"app": self.trees["tools"]})
        self.assertEqual(alone["app"], self.keys()["tools"])

    def test_an_unreachable_stage_is_no_input_and_is_never_resolved(self):
        text = "FROM nginx AS unused\nFROM alpine:3.20\n"
        resolver = Resolver({ALPINE: digest("1")})
        keys = self.keys(texts={"app": text}, trees={"app": self.trees["tools"]}, resolver=resolver)
        self.assertEqual(resolver.calls, [ALPINE])
        self.assertEqual(keys["app"], imagekey.key_of(self.trees["tools"], BUILDER, {ALPINE: digest("1")}, {}))

    def test_a_missing_copy_source_takes_precedence_over_an_unreachable_base_registry(self):
        registry = mock.Mock()
        answers = {ALPINE: imageresolve.Answer(imageresolve.UNAVAILABLE),
                   BUSYBOX: imageresolve.Answer(imageresolve.MISSING)}
        registry.inspect.side_effect = lambda name, _stop: answers[name]

        def resolver(names):
            return imageresolve.resolve(self.store, names, registry, check_seconds=0, now=0)

        text = "FROM nginx AS unused\nFROM alpine:3.20\nCOPY --from=busybox /b /b\n"
        with self.assertRaises(ProgonError) as caught:
            self.keys(texts={"app": text}, resolver=resolver)
        self.assertEqual((caught.exception.code, caught.exception.details["ref"]), ("image_base_not_found", BUSYBOX))

    def test_a_base_whose_config_was_never_read_leaves_the_key_pending(self):
        graphs = {"app": dockerfile.parse("FROM alpine:3.20\n")}
        keyed = imagekey.chain_keys(graphs, {"app": self.trees["tools"]}, "app", BUILDER,
                                    Resolver({ALPINE: digest("1")}, unread=[ALPINE]), self.store)
        self.assertEqual((keyed["app"].key, keyed["app"].pending), (None, [ALPINE]))

    def test_keys_come_from_trees_metadata_and_keymeta_without_contents_or_images(self):
        cold = self.keys()
        self.store.write_keymeta(cold["base"], {"key": cold["base"], "config_digest": digest("4"),
                                                "onbuild": ["COPY --from=progon.local/tools /t /t"]})
        refuse = mock.Mock(side_effect=AssertionError("content or an image was read"))
        with mock.patch.object(docker.Docker, "image_inspect", refuse), \
                mock.patch.object(docker.Docker, "run", refuse), mock.patch.object(imagecontext, "receive", refuse):
            warm = self.keys()
        self.assertEqual(warm, cold)
        self.assertFalse((Path(self.store.path) / "contexts").exists())


if __name__ == "__main__":
    unittest.main()
