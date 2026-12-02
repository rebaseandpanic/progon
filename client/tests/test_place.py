"""The place of a mutant (`progon.adapters.place`): the exact fragment, the binding area, the path around a Python
function, the position, and the snapshot read without following links."""

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from progon.adapters import place
from progon.adapters.place import Hunk, Snapshot, Span

FILE = "pkg/m.py"


def span_of(text, needle, occurrence=0):
    """The Span of the `occurrence`-th `needle` in `text` (1-based line and column, the end exclusive)."""
    at = -1
    for _ in range(occurrence + 1):
        at = text.index(needle, at + 1)

    def point(offset):
        line = text.count("\n", 0, offset) + 1
        return line, offset - (text.rfind("\n", 0, offset) + 1) + 1

    return Span(point(at), point(at + len(needle)))


class SnapshotCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.count = 0

    def snapshot(self, files, workdir=""):
        """A new snapshot root holding `files` ({tree path: text})."""
        self.count += 1
        root = Path(self.tmp.name) / ("src%d" % self.count)
        root.mkdir()
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8")
        return Snapshot(str(root), workdir)

    def fp(self, text, needle, occurrence=0, replacement="X", python=True, mutator="M"):
        return place.fingerprint(self.snapshot({FILE: text}), FILE, span_of(text, needle, occurrence), replacement,
                                 mutator, python=python)


# Row 1: the pairs of snapshot texts whose mutants must be the same place, and those that must not.
SAME = [
    # an edit above a function moves it whole at the same level (edge 3)
    ("edit above a top-level function",
     "def f(x):\n    return x + 1\n", "x + 1", 0,
     "import os\n\nLIMIT = 3\n\n\ndef g():\n    pass\n\n\ndef f(x):\n    return x + 1\n", "x + 1", 0),
    ("edit above a method in its class",
     "class A:\n    def m(self, x):\n        return x + 1\n", "x + 1", 0,
     "class A:\n    size = 2\n\n    def n(self):\n        pass\n\n    def m(self, x):\n        return x + 1\n",
     "x + 1", 0),
]

DIFFERENT = [
    ("the same edit in two places of one function (edge 1)",
     "def f(x):\n    a = x + 1\n    b = x + 1\n", "x + 1", 0,
     "def f(x):\n    a = x + 1\n    b = x + 1\n", "x + 1", 1),
    ("the body of a multi-line fragment changed (edge 4)",
     "def f(x):\n    return g(x,\n             1)\n", "g(x,\n             1)", 0,
     "def f(x):\n    return g(x,\n             2)\n", "g(x,\n             2)", 0),
    ("a line moved to the other branch",
     "def f(x):\n    if x:\n        y = x + 1\n    else:\n        pass\n", "x + 1", 0,
     "def f(x):\n    if x:\n        pass\n    else:\n        y = x + 1\n", "x + 1", 0),
    ("a block moved to another function",
     "def f(x):\n    y = x + 1\n\n\ndef g(x):\n    pass\n", "x + 1", 0,
     "def f(x):\n    pass\n\n\ndef g(x):\n    y = x + 1\n", "x + 1", 0),
    ("a whole def moved between if and else",
     "if C:\n    def f(x):\n        return x + 1\nelse:\n    pass\n", "x + 1", 0,
     "if C:\n    pass\nelse:\n    def f(x):\n        return x + 1\n", "x + 1", 0),
    ("a whole def moved between two with of other headers",
     "with a():\n    def f(x):\n        return x + 1\nwith b():\n    pass\n", "x + 1", 0,
     "with a():\n    pass\nwith b():\n    def f(x):\n        return x + 1\n", "x + 1", 0),
    ("a whole def moved between two for of other headers",
     "for i in a:\n    def f(x):\n        return x + 1\nfor j in b:\n    pass\n", "x + 1", 0,
     "for i in a:\n    pass\nfor j in b:\n    def f(x):\n        return x + 1\n", "x + 1", 0),
    ("a whole def moved between two try of other headers",
     "try:\n    def f(x):\n        return x + 1\nexcept ValueError:\n    pass\n"
     "try:\n    pass\nexcept KeyError:\n    pass\n", "x + 1", 0,
     "try:\n    pass\nexcept ValueError:\n    pass\n"
     "try:\n    def f(x):\n        return x + 1\nexcept KeyError:\n    pass\n", "x + 1", 0),
    ("a whole def moved between the same case number of two matches of one subject (edge 10a)",
     'match mode:\n    case "dev":\n        def f(x):\n            return x + 1\n'
     'match mode:\n    case "prod":\n        pass\n', "x + 1", 0,
     'match mode:\n    case "dev":\n        pass\n'
     'match mode:\n    case "prod":\n        def f(x):\n            return x + 1\n', "x + 1", 0),
    ("a whole def moved between the same case number of two matches with other guards",
     'match mode:\n    case _ if dev:\n        def f(x):\n            return x + 1\n'
     'match mode:\n    case _ if prod:\n        pass\n', "x + 1", 0,
     'match mode:\n    case _ if dev:\n        pass\n'
     'match mode:\n    case _ if prod:\n        def f(x):\n            return x + 1\n', "x + 1", 0),
    ("a method moved to another class, its text the same",
     "class A:\n    def m(self, x):\n        return x + 1\n\n\nclass B:\n    pass\n", "x + 1", 0,
     "class A:\n    pass\n\n\nclass B:\n    def m(self, x):\n        return x + 1\n", "x + 1", 0),
    ("the decorator edited",
     "@one\ndef f(x):\n    return x + 1\n", "x + 1", 0,
     "@two\ndef f(x):\n    return x + 1\n", "x + 1", 0),
    ("a comment edited inside a parenthesized multi-line decorator, before its expression",
     "@(\n    # one\n    deco\n)\ndef f(x):\n    return x + 1\n", "x + 1", 0,
     "@(\n    # two\n    deco\n)\ndef f(x):\n    return x + 1\n", "x + 1", 0),
    ("a default argument edited",
     "def f(x, step=1):\n    return x + 1\n", "x + 1", 0,
     "def f(x, step=2):\n    return x + 1\n", "x + 1", 0),
    ("an annotation edited",
     "def f(x: int):\n    return x + 1\n", "x + 1", 0,
     "def f(x: float):\n    return x + 1\n", "x + 1", 0),
    ("an edit inside the function",
     "def f(x):\n    y = 0\n    return x + 1\n", "x + 1", 0,
     "def f(x):\n    y = 5\n    return x + 1\n", "x + 1", 0),
    ("lines swapped inside the function",
     "def f(x):\n    a = 1\n    b = 2\n    return x + 1\n", "x + 1", 0,
     "def f(x):\n    b = 2\n    a = 1\n    return x + 1\n", "x + 1", 0),
    ("a twin of the line inserted inside the function",
     "def f(x):\n    return x + 1\n", "x + 1", 0,
     "def f(x):\n    y = x + 1\n    return x + 1\n", "x + 1", 1),
]

FILE_DIFFERENT = [
    ("the area file: an edit of any line",
     "const a = 1;\nfunction f(x) { return x + 1; }\n", "x + 1", 0,
     "const a = 2;\nfunction f(x) { return x + 1; }\n", "x + 1", 0),
    ("the area file: an edit below",
     "function f(x) { return x + 1; }\n", "x + 1", 0,
     "function f(x) { return x + 1; }\nconst b = 3;\n", "x + 1", 0),
]


class RecognitionTest(SnapshotCase):
    """Row 1: equal and different only together catch a constant digest and one by the file's line number."""

    def pair(self, case, python=True):
        _, before, needle_before, at_before, after, needle_after, at_after = case
        first = self.fp(before, needle_before, at_before, python=python)
        second = self.fp(after, needle_after, at_after, python=python)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        return first, second

    def test_same_place_same_fingerprint(self):
        for case in SAME:
            with self.subTest(case[0]):
                first, second = self.pair(case)
                self.assertEqual(first, second)

    def test_other_place_other_fingerprint(self):
        for case in DIFFERENT:
            with self.subTest(case[0]):
                first, second = self.pair(case)
                self.assertNotEqual(first, second)

    def test_file_area_any_edit_other_fingerprint(self):
        for case in FILE_DIFFERENT:
            with self.subTest(case[0]):
                first, second = self.pair(case, python=False)
                self.assertNotEqual(first, second)

    def test_file_area_same_text_same_fingerprint(self):
        text = "const a = 1;\nfunction f(x) { return x + 1; }\n"
        self.assertEqual(self.fp(text, "x + 1", python=False), self.fp(text, "x + 1", python=False))

    def test_whole_def_moved_changes_only_the_path(self):
        before = "if C:\n    def f(x):\n        return x + 1\nelse:\n    pass\n"
        after = "if C:\n    pass\nelse:\n    def f(x):\n        return x + 1\n"
        first, second = self.fp(before, "x + 1"), self.fp(after, "x + 1")
        self.assertEqual(first["area"]["digest"], second["area"]["digest"])
        self.assertEqual(first["position"], second["position"])
        self.assertEqual(first["area"]["path"], [{"kind": "if", "header": ["C"], "branch": "body"}])
        self.assertEqual(second["area"]["path"], [{"kind": "if", "header": ["C"], "branch": "orelse"}])


class AreaTest(SnapshotCase):
    """Row 2: the binding area of a change and the path around a Python function."""

    def area(self, text, needle, occurrence=0, python=True):
        span = span_of(text, needle, occurrence)
        return place.Source(text).area(span.start[0], span.end[0], python)

    def test_area_by_position(self):
        decorated = "import os\n\n\n@cache\n@trace(1)\ndef f(x):\n    return x + 1\n\n\nTAIL = 2\n"
        nested = ("def outer(x):\n    def inner(y):\n        return y * 2\n    k = lambda z: z - 3\n"
                  "    return inner(x)\n")
        cases = [
            ("decorated top-level def: from the first decorator to its end", decorated, "x + 1", (4, 7)),
            ("async def", "async def f(x):\n    return await g(x + 1)\n", "x + 1", (1, 2)),
            ("a nested def belongs to the outer function", nested, "y * 2", (1, 5)),
            ("a lambda belongs to the outer function", nested, "z - 3", (1, 5)),
            ("a method of a class", "class A:\n    x = 1\n\n    def m(self):\n        return 4 + 5\n", "4 + 5",
             (4, 5)),
        ]
        for name, text, needle, (first, last) in cases:
            with self.subTest(name):
                found = self.area(text, needle)
                self.assertEqual((found.kind, found.first, found.last), ("function", first, last))
                self.assertEqual(found.text, "\n".join(text.split("\n")[first - 1:last]))
        # the function's exact text: each of its lines with its own line end
        mixed = "X = 0\n\n\ndef f(x):\r\n    y = 1\n    return x + 1\r\n"
        self.assertEqual(self.area(mixed, "x + 1").text, "def f(x):\r\n    y = 1\n    return x + 1")

    def test_file_area(self):
        cases = [
            ("module level", "X = 1 + 2\n\n\ndef f():\n    pass\n", "1 + 2"),
            ("a class body outside a method", "class A:\n    size = 1 + 2\n\n    def m(self):\n        pass\n",
             "1 + 2"),
            ("a lambda outside every function", "key = lambda v: v + 7\n", "v + 7"),
            ("a change across the end of a function", "def f():\n    return 1\nX = 2\n", "1\nX = 2"),
            ("a change across the start of a function", "X = 2\ndef f():\n    return 1\n", "2\ndef f"),
            ("the line above a decorator", "# note\n@d\ndef f():\n    return 1\n", "# note"),
        ]
        for name, text, needle in cases:
            with self.subTest(name):
                found = self.area(text, needle)
                self.assertEqual((found.kind, found.text, found.path), ("file", text, None))

    def test_not_python_is_the_file(self):
        text = "def f(x):\n    return x + 1\n"
        self.assertEqual(self.area(text, "x + 1", python=False).kind, "file")

    def test_the_area_text_is_digested_once_per_file(self):
        text = "def f(x):\n    return x + 1 - 2\n\n\ndef f2(x):\n    return x + 1 - 2\n"
        snap = self.snapshot({FILE: text})
        with mock.patch.object(place, "digest", wraps=place.digest) as counted:
            for needle, occurrence in (("x + 1", 0), ("1 - 2", 0), ("x + 1", 1)):
                self.assertIsNotNone(place.fingerprint(snap, FILE, span_of(text, needle, occurrence), "y", "M",
                                                       python=True))
            for needle in ("x + 1", "1 - 2"):
                self.assertIsNotNone(place.fingerprint(snap, FILE, span_of(text, needle), "y", "M"))
        hashed = [call.args[0] for call in counted.call_args_list]
        # each function's text and the file's once, however many mutants lie in them
        self.assertEqual(sorted(hashed), sorted(["def f(x):\n    return x + 1 - 2", "def f2(x):\n    return x + 1 - 2",
                                                 text]))

    def test_no_area(self):
        twin_classes = ("class A:\n    def m(self):\n        return 1 + 1\n\n\n"
                        "class A:\n    def m(self):\n        return 1 + 1\n")
        redefined = "def f():\n    return 1 + 1\n\n\ndef f():\n    return 1 + 1\n"
        cases = [
            ("a file ast cannot read", "def f(:\n    return 1 + 1\n", 0),
            ("the first of two same-named classes with the same method", twin_classes, 0),
            ("the second of them", twin_classes, 1),
            ("the first of a def defined again with the same text", redefined, 0),
            ("the second of them", redefined, 1),
        ]
        for name, text, occurrence in cases:
            with self.subTest(name):
                self.assertIsNone(self.area(text, "1 + 1", occurrence))
                self.assertIsNone(self.fp(text, "1 + 1", occurrence))

    def test_a_function_starts_at_the_sign_of_its_first_decorator(self):
        text = "x = a @ b\n\n\nclass A:\n    @(\n        # why\n        deco\n    )\n    @other\n" \
               "    def m(self):\n        return 1 + 1\n"
        found = self.area(text, "1 + 1")
        self.assertEqual((found.first, found.last), (5, 11))
        self.assertTrue(found.text.startswith("    @(\n        # why"))
        # its `@`, not another operator between it and the expression on a later line; with lone \r line ends too
        nested = "@(\n    (\n        deco\n    )\n)\ndef f():\n    return 1 + 1\n"
        self.assertEqual((self.area(nested, "1 + 1").first, self.area(nested, "1 + 1").last), (1, 7))
        carriage = place.Source("X = 0\r@deco\rdef f():\r    return 1 + 1\r").area(4, 4, python=True)
        self.assertEqual((carriage.first, carriage.last), (2, 4))

    def test_same_method_in_other_classes_is_no_twin(self):
        text = "class A:\n    def m(self):\n        return 1 + 1\n\n\nclass B:\n    def m(self):\n        return 1 + 1\n"
        self.assertEqual(self.area(text, "1 + 1", 0).first, 2)
        self.assertEqual(self.area(text, "1 + 1", 1).first, 7)

    def test_path(self):
        cases = [
            ("class: its name and bases",
             "class A(Base, metaclass=Meta):\n    def m(self):\n        return 1 + 1\n",
             [{"kind": "class", "header": ["A", "Base", "metaclass=Meta"], "branch": "body"}]),
            ("if: its condition and branch",
             "if sys.version_info < (3, 12):\n    pass\nelse:\n    def f():\n        return 1 + 1\n",
             [{"kind": "if", "header": ["sys.version_info < (3, 12)"], "branch": "orelse"}]),
            ("with in for: innermost first",
             "for name in items:\n    with open(name) as fh:\n        def f():\n            return 1 + 1\n",
             [{"kind": "with", "header": ["open(name)", "fh"], "branch": "body"},
              {"kind": "for", "header": ["name", "items"], "branch": "body"}]),
            ("try: its handlers and the handler",
             "try:\n    import a\nexcept ImportError as e:\n    def f():\n        return 1 + 1\n",
             [{"kind": "try", "header": ["ImportError as e"], "branch": "handler 0"}]),
            ("try: its body, a bare except",
             "try:\n    def f():\n        return 1 + 1\nexcept:\n    pass\n",
             [{"kind": "try", "header": [""], "branch": "body"}]),
            ("try: its else, a handler without a name",
             "try:\n    pass\nexcept KeyError:\n    pass\nelse:\n    def f():\n        return 1 + 1\n",
             [{"kind": "try", "header": ["KeyError"], "branch": "orelse"}]),
            ("try: its finally",
             "try:\n    pass\nfinally:\n    def f():\n        return 1 + 1\n",
             [{"kind": "try", "header": [], "branch": "finalbody"}]),
            ("with: an item without a target",
             "with lock:\n    def f():\n        return 1 + 1\n",
             [{"kind": "with", "header": ["lock", ""], "branch": "body"}]),
            ("while: its condition",
             "while ready():\n    def f():\n        return 1 + 1\n",
             [{"kind": "while", "header": ["ready()"], "branch": "body"}]),
            ("match: its subject and the case",
             "match mode:\n    case 1:\n        pass\n    case _:\n        def f():\n            return 1 + 1\n",
             [{"kind": "match", "header": ["mode", "_", ""], "branch": "case 1"}]),
            ("match: the guard of the case",
             "match mode:\n    case \"dev\" if debug:\n        def f():\n            return 1 + 1\n",
             [{"kind": "match", "header": ["mode", '"dev"', "debug"], "branch": "case 0"}]),
            ("a module-level function", "def f():\n    return 1 + 1\n", []),
        ]
        for name, text, path in cases:
            with self.subTest(name):
                self.assertEqual(self.area(text, "1 + 1").path, path)
                self.assertEqual(self.fp(text, "1 + 1")["area"]["path"], path)

    @unittest.skipUnless(sys.version_info >= (3, 12), "class type parameters are parsed from Python 3.12")
    def test_class_type_parameters_are_of_its_header(self):
        text = "class A[T](Base):\n    def m(self):\n        return 1 + 1\n"
        self.assertEqual(self.area(text, "1 + 1").path,
                         [{"kind": "class", "header": ["A", "T", "Base"], "branch": "body"}])
        moved = ("class A[T]:\n    def m(self):\n        return 1 + 1\n\n\nclass A[U]:\n    pass\n",
                 "class A[T]:\n    pass\n\n\nclass A[U]:\n    def m(self):\n        return 1 + 1\n")
        self.assertNotEqual(self.fp(moved[0], "1 + 1"), self.fp(moved[1], "1 + 1"))


class FragmentTest(SnapshotCase):
    """Row 3: the exact fragment, the hunk, the position and the replacement."""

    def test_spans_with_one_start_and_replacement(self):
        text = "def f(a, b, c):\n    return a + b * c\n"
        shorter, longer = self.fp(text, "a + b"), self.fp(text, "a + b * c")
        self.assertEqual(shorter["fragment"], "a + b")
        self.assertEqual(longer["fragment"], "a + b * c")
        self.assertNotEqual(shorter, longer)

    def test_multi_line_span(self):
        text = "def f(x):\n    return g(x,\n             1)\n"
        found = self.fp(text, "g(x,\n             1)")
        self.assertEqual(found["fragment"], "g(x,\n             1)")
        self.assertEqual(found["position"], {"line": 1, "start": 12, "end": 16})
        # the exact text, its own line ends included, from column 1 to the end of a line (column len + 1), and an
        # empty span; an end inside its last line and at column 1 of a line
        mixed = "a = 1\r\nb = 2\nc = 3\rd = 4\ne = 5\n"
        snapshot = self.snapshot({FILE: mixed})
        cases = [
            (Span((1, 3), (4, 4)), "= 1\r\nb = 2\nc = 3\rd ="),
            (Span((1, 1), (5, 1)), "a = 1\r\nb = 2\nc = 3\rd = 4\n"),
            (Span((1, 6), (2, 2)), "\r\nb"),
            (Span((2, 3), (2, 3)), ""),
        ]
        for span, fragment in cases:
            with self.subTest(span=span):
                found = place.fingerprint(snapshot, FILE, span, "y", "M")
                self.assertEqual(found["fragment"], fragment)

    def test_position_from_the_area_start(self):
        text = "import os\n\n\ndef f(x):\n    y = 2\n    return x + 1\n"
        self.assertEqual(self.fp(text, "x + 1")["position"], {"line": 2, "start": 12, "end": 17})
        self.assertEqual(self.fp(text, "x + 1", python=False)["position"], {"line": 5, "start": 12, "end": 17})

    def test_hunk(self):
        text = "X = 0\n\n\ndef f(x):\n    a = 1\n    b = 2\n    c = 3\n    return a\n"
        snapshot = self.snapshot({FILE: text})
        found = place.fingerprint(snapshot, FILE, Hunk([5, 7]), "    a = 9\n    b = 2\n    c = 8", "M", python=True)
        self.assertEqual(found["fragment"], "    a = 1\n    b = 2\n    c = 3")
        self.assertEqual(found["gaps"], [1])
        self.assertEqual(found["position"], {"line": 1, "whole_lines": True})
        self.assertEqual(found["replacement"], "    a = 9\n    b = 2\n    c = 8")
        self.assertEqual(found["area"]["kind"], "function")
        other = place.fingerprint(snapshot, FILE, Hunk([5, 6, 7]), "    a = 9\n    b = 2\n    c = 8", "M", python=True)
        self.assertNotEqual(found, other)
        # a hunk of the file's first line, the first line of a function (its `def`): in that function's area
        first = place.fingerprint(self.snapshot({FILE: "def f(x=1):\n    return x\n"}), FILE, Hunk([1]),
                                  "def f(x=2):", "M", python=True)
        self.assertEqual((first["fragment"], first["area"]["kind"], first["position"]),
                         ("def f(x=1):", "function", {"line": 0, "whole_lines": True}))

    def test_replacement(self):
        text = "def f(x):\n    log(x)\n    return x\n"
        deletion = self.fp(text, "log(x)", replacement="")
        self.assertEqual(deletion["replacement"], "")
        self.assertIsNone(self.fp(text, "log(x)", replacement=None))
        self.assertNotEqual(deletion, self.fp(text, "log(x)", replacement="pass"))

    def test_fields(self):
        found = self.fp("def f(x):\n    return x + 1\n", "x + 1", replacement="x - 1", mutator="Arith")
        self.assertEqual(set(found), {"format", "scope", "mutator", "area", "position", "fragment", "gaps",
                                      "replacement", "tree"})
        self.assertEqual((found["format"], found["mutator"], found["tree"], found["gaps"]),
                         (place.FORMAT, "Arith", FILE, []))
        self.assertTrue(found["area"]["digest"].startswith("sha256:"))
        self.assertNotIn("return", found["area"]["digest"])

    def test_scope(self):
        text = "func f(x int) int { return x + 1 }\n"
        snapshot = self.snapshot({FILE: text})
        found = place.fingerprint(snapshot, FILE, span_of(text, "x + 1"), "x - 1", "M", scope="f")
        self.assertEqual(found["scope"], "f")
        self.assertNotEqual(found, place.fingerprint(snapshot, FILE, span_of(text, "x + 1"), "x - 1", "M", scope="g"))

    def test_no_fingerprint(self):
        text = "def f(x):\n    return x + 1\n"
        snapshot = self.snapshot({FILE: text})
        cases = [
            ("a span past the end of the file", Span((2, 5), (4, 1)), None),
            ("a span past the end of its line", Span((2, 5), (2, 40)), None),
            ("a span that ends before it starts", Span((2, 10), (2, 5)), None),
            ("a hunk line past the end of the file", Hunk([2, 9]), None),
            ("an empty hunk", Hunk([]), None),
            # one column past a line's end (len + 2), at either end of a span
            ("a start one past its line's end", Span((1, 11), (2, 5)), None),
            ("an end one past its line's end", Span((1, 1), (2, 18)), None),
            ("a start one past its line's end, to the end of the file", Span((1, 11), (3, 1)), None),
        ]
        for name, change, _ in cases:
            with self.subTest(name):
                self.assertIsNone(place.fingerprint(snapshot, FILE, change, "y", "M", python=True))
        # the end of the file is column 1 of the line after the last only when the file ends with a line end
        unended = self.snapshot({FILE: "def f(x):\n    y = x\n    return x + 1"})
        self.assertIsNone(place.fingerprint(unended, FILE, Span((3, 5), (4, 1)), "y", "M", python=True))
        self.assertIsNotNone(place.fingerprint(snapshot, FILE, Span((2, 5), (3, 1)), "y", "M", python=True))

    def test_long_text_kept_as_digest(self):
        body = "a" * (place.TEXT_LIMIT + 1)
        text = "def f():\n    return '%s'\n" % body
        found = self.fp(text, "'%s'" % body, replacement=body)
        self.assertEqual(found["fragment"], "sha256:" + hashlib.sha256(("'%s'" % body).encode()).hexdigest())
        self.assertEqual(found["replacement"], "sha256:" + hashlib.sha256(body.encode()).hexdigest())
        other = self.fp(text.replace(body, body[:-1] + "b"), "'%s'" % (body[:-1] + "b"), replacement=body)
        self.assertNotEqual(found["fragment"], other["fragment"])
        self.assertEqual(place.stored("sha256:abc"),
                         "sha256:" + hashlib.sha256(b"sha256:abc").hexdigest())  # a text read as a digest
        self.assertEqual(place.stored("x"), "x")
        self.assertEqual(place.stored("a" * place.TEXT_LIMIT), "a" * place.TEXT_LIMIT)  # not longer: kept as it is


class SnapshotReadTest(SnapshotCase):
    """Row 4: a file of the snapshot is read without following a link."""

    def setUp(self):
        super().setUp()
        self.text = "def f(x):\n    return x + 1\n"
        self.snap = self.snapshot({FILE: self.text, "sub/m.py": self.text})
        root = Path(self.snap.root)
        outside = Path(self.tmp.name) / "outside.py"
        outside.write_text(self.text, encoding="utf-8")
        os.symlink("m.py", root / "pkg" / "inner.py")
        os.symlink(str(outside), root / "pkg" / "out.py")
        os.symlink("pkg", root / "linked")

    def test_regular_file(self):
        self.assertEqual(self.snap.text(FILE), self.text)
        self.assertEqual(self.snap.source(FILE).lines, ["def f(x):", "    return x + 1"])
        self.assertEqual(self.snap.source(FILE).ends, ["\n", "\n"])
        # every line end counts (\r\n, \r, \n); a last line without one ends in "", and an empty file is one line
        snap = self.snapshot({"a.py": "a\r\nb\rc", "b.py": "one", "c.py": ""})
        for tree, lines, ends in (("a.py", ["a", "b", "c"], ["\r\n", "\r", ""]), ("b.py", ["one"], [""]),
                                  ("c.py", [""], [""])):
            with self.subTest(tree):
                self.assertEqual((snap.source(tree).lines, snap.source(tree).ends), (lines, ends))

    def test_workdir(self):
        snap = Snapshot(self.snap.root, "sub")
        self.assertEqual(snap.tree_path("m.py"), "sub/m.py")
        # the working directory and `file` are split at "/", their "." parts left out
        self.assertEqual(Snapshot(self.snap.root, "./sub").tree_path("./m.py"), "sub/m.py")
        found = place.fingerprint(snap, "m.py", span_of(self.text, "x + 1"), "y", "M")
        self.assertEqual(found["tree"], "sub/m.py")

    def test_not_read(self):
        cases = [
            ("a link to a file inside", "pkg/inner.py"),
            ("a link to a file outside", "pkg/out.py"),
            ("below a link to a directory", "linked/m.py"),
            ("a missing file", "pkg/none.py"),
            ("a path that goes up", "../outside.py"),
            ("an absolute path", str(Path(self.tmp.name) / "outside.py")),
        ]
        for name, file in cases:
            with self.subTest(name):
                tree = self.snap.tree_path(file)
                self.assertTrue(tree is None or self.snap.text(tree) is None)
                if name in ("a path that goes up", "an absolute path"):
                    self.assertIsNone(tree)  # tree_path: None for a path that is absolute or goes up
                self.assertIsNone(place.fingerprint(self.snap, file, span_of(self.text, "x + 1"), "y", "M"))

    def test_a_path_that_is_not_in_the_snapshot_is_not_read(self):
        # the read refuses what tree_path refuses, also when called directly
        for tree in ("../outside.py", str(Path(self.tmp.name) / "outside.py"), "", "pkg/./m.py", "pkg//m.py",
                     "./pkg/m.py", "pkg/m.py/"):
            with self.subTest(tree=tree):
                self.assertIsNone(self.snap.text(tree))
                self.assertIsNone(self.snap.source(tree))
        self.assertEqual(self.snap.text("pkg/m.py"), self.text)  # the same file by its path in the snapshot

    def test_missing_snapshot(self):
        snap = Snapshot(str(Path(self.tmp.name) / "gone"))
        self.assertIsNone(snap.text(FILE))
        self.assertIsNone(place.fingerprint(snap, FILE, span_of(self.text, "x + 1"), "y", "M"))


if __name__ == "__main__":
    unittest.main()
