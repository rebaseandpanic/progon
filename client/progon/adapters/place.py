"""The place of a mutant in the run's snapshot: what a mutation adapter builds its part of a mutant's fingerprint from.

A fingerprint says exactly what a mutant changes and where, so that a later run can recognise the same mutant while
the code around it is unchanged, and never recognise a different one:

- the exact source text the mutant changes (`fragment`), from its start to its end, an end inside a line included; a
  tool that reports a diff gives a hunk instead: the original lines from the first changed one to the last, whole,
  with the unchanged lines between them marked (`gaps`);
- the replacement (`replacement`): "" for a known deletion; a mutant whose replacement is not known has no
  fingerprint;
- its binding area (`area`) and its position inside that area (`position`): the line from the area's start and the
  columns, or "whole lines" for a hunk. A Python function's area also has the path of the compound statements it lies
  in (`area.path`).

The binding area is decided here only:

- for Python (mutmut, Cosmic Ray), the function the change lies in: a `def` or `async def` that is not inside any
  function (it may lie in a class or a compound statement), from the `@` of its first decorator to its last line, by
  `ast` of the snapshot's text; nested `def`s and `lambda`s belong to the function around them. A change outside every
  function (the module, a class body outside a method) or across a function's edge has the area "file". A file `ast`
  cannot read has no area, nor has a function when another function of the file has the same text and the same path;
- for every other tool, the whole file.

The area is kept as the digest of its text: any edit inside it (for "file", inside the file) changes the fingerprint;
an edit above a function that only moves it does not. Long texts are kept as digests too (`stored`), never cut.

Files are read from the snapshot (`src/` of the run) without following a link: a link, or a file that is not there,
reads as None and gives no fingerprint.
"""

import ast
import bisect
import hashlib
import io
import os
import re
import tokenize
import warnings
from collections import namedtuple

from .. import links

FORMAT = 1  # the form of the adapter's part of a fingerprint; a new form never matches a fingerprint of an old one
DIGEST = "sha256:"  # the prefix of a text kept as its digest
TEXT_LIMIT = 256  # a fragment or replacement longer than this (in characters) is kept as its digest
FUNCTION = "function"
FILE = "file"

_LINE_END = re.compile(r"\r\n|\r|\n")  # the line ends `ast` counts lines by

# A change the tool gives as a span: (line, column) of its start and of its end, both 1-based, the end exclusive
# (mutation-testing-elements' `location`).
Span = namedtuple("Span", "start end")
# A change the tool gives as a diff hunk: the original line numbers (1-based) the hunk changes.
Hunk = namedtuple("Hunk", "changed")
# A binding area: its kind, its text, its first and last line in the file, its path (Python functions; else None), the
# function's name (else None) and the digest of its text, taken once.
Area = namedtuple("Area", "kind text first last path name digest")


def digest(text):
    """The digest a text is kept as: `sha256:<hex>` of its UTF-8."""
    return DIGEST + hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def stored(text):
    """A fragment or replacement as a fingerprint keeps it: itself, or its digest when it is longer than TEXT_LIMIT or
    could be read as a digest. Two texts are kept alike exactly when they are equal."""
    if len(text) > TEXT_LIMIT or text.startswith(DIGEST):
        return digest(text)
    return text


class Source:
    """The text of one file of the snapshot, by lines. `lines` hold no line end; `ends` the end of each line ("" for a
    last line without one)."""

    def __init__(self, text):
        self.text = text
        self.lines, self.ends = [], []
        start = 0
        for match in _LINE_END.finditer(text):
            self.lines.append(text[start:match.start()])
            self.ends.append(match.group())
            start = match.end()
        if start < len(text) or not text:
            self.lines.append(text[start:])
            self.ends.append("")
        self._functions = None  # (parsed, [Area], [twinned]) of the top-level functions, when asked for
        self._file = None  # the Area of the whole file, when asked for

    def _joined(self, first, last):
        """Lines `first` to `last` (1-based, inclusive), with the ends between them, without the last one's."""
        return "".join(self.lines[n - 1] + self.ends[n - 1] for n in range(first, last)) + self.lines[last - 1]

    def fragment(self, span):
        """The exact text from `span.start` to `span.end`; None when the span does not lie in the file. An end at
        column 1 of the line after the last one, in a file that ends with a line end, is the end of the file."""
        (first, start), (last, end) = span
        if last == len(self.lines) + 1 and end == 1 and self.ends and self.ends[-1] and first <= len(self.lines):
            if not 1 <= start <= len(self.lines[first - 1]) + 1:
                return None
            return self.lines[first - 1][start - 1:] + self.ends[first - 1] + "".join(
                self.lines[n - 1] + self.ends[n - 1] for n in range(first + 1, last))
        if not 1 <= first <= last <= len(self.lines):
            return None
        if not 1 <= start <= len(self.lines[first - 1]) + 1 or not 1 <= end <= len(self.lines[last - 1]) + 1:
            return None
        if first == last:
            return self.lines[first - 1][start - 1:end - 1] if start <= end else None
        text = self.lines[first - 1][start - 1:] + self.ends[first - 1]
        text += "".join(self.lines[n - 1] + self.ends[n - 1] for n in range(first + 1, last))
        return text + self.lines[last - 1][:end - 1]

    def hunk(self, hunk):
        """(text, first, last, gaps) of a hunk: the original lines from its first changed line to its last, whole, and
        the offsets (from the first) of the unchanged lines between them; None when a line is not in the file."""
        changed = set(hunk.changed)
        if not changed or min(changed) < 1 or max(changed) > len(self.lines):
            return None
        first, last = min(changed), max(changed)
        gaps = [n - first for n in range(first, last + 1) if n not in changed]
        return self._joined(first, last), first, last, gaps

    def matches(self, first, tool_lines):
        """Whether the tool's text of lines `first`.. (`tool_lines`) is the snapshot's, line by line without the
        whitespace at either end. The tool's empty line after the file's last line end is the end of the file."""
        if (tool_lines and tool_lines[-1] == "" and first - 1 + len(tool_lines) == len(self.lines) + 1
                and self.ends and self.ends[-1]):
            tool_lines = tool_lines[:-1]
        if first < 1 or first - 1 + len(tool_lines) > len(self.lines):
            return False
        return all(self.lines[first - 1 + i].strip() == line.strip() for i, line in enumerate(tool_lines))

    def area(self, first, last, python=False):
        """The binding area of a change over lines `first` to `last`: an Area, or None when there is none."""
        if not python:
            return self._whole()
        parsed, functions, twinned = self._python_functions()
        if not parsed:
            return None
        for function, twin in zip(functions, twinned):
            if function.first <= first <= function.last or function.first <= last <= function.last:
                if function.first <= first and last <= function.last:
                    return None if twin else function  # a twin: the record could not tell the two apart
                break  # functions do not overlap: a change starting or ending in this one is in no other
        return self._whole()

    def _whole(self):
        if self._file is None:
            self._file = Area(FILE, self.text, 1, len(self.lines), None, None, digest(self.text))
        return self._file

    def _python_functions(self):
        if self._functions is None:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")  # SyntaxWarning of the project's code is not progon's to print
                    tree = ast.parse(self.text)
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                self._functions = (False, [], [])
            else:
                ats = self._decorator_signs()
                if ats is None:
                    self._functions = (False, [], [])
                else:
                    found = []
                    self._collect(tree.body, (), found, ats)
                    # twins: functions of one text and one path, found once for the file
                    keys = [(function.digest, repr(function.path)) for function in found]
                    counts = {}
                    for key in keys:
                        counts[key] = counts.get(key, 0) + 1
                    self._functions = (True, found, [counts[key] > 1 for key in keys])
        return self._functions

    def _decorator_signs(self):
        """The (line, column) of every `@` operator token, in order; None when the text cannot be tokenized. A
        decorator starts at its `@`, which may lie lines above its expression (`@(`, a comment, the expression)."""
        signs = []
        try:
            for token in tokenize.generate_tokens(io.StringIO(self.text, newline=None).readline):
                if token.type == tokenize.OP and token.string == "@":
                    signs.append(token.start)
        except (tokenize.TokenError, SyntaxError):
            return None
        return signs

    def _collect(self, statements, path, found, ats):
        for node in statements:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                first = node.lineno
                if node.decorator_list:
                    expression = node.decorator_list[0]
                    # the last `@` before the first decorator's expression is that decorator's own
                    at = bisect.bisect_left(ats, (expression.lineno, expression.col_offset)) - 1
                    first = ats[at][0] if at >= 0 else expression.lineno
                text = self._joined(first, node.end_lineno)
                found.append(Area(FUNCTION, text, first, node.end_lineno, list(path), node.name, digest(text)))
                continue  # what lies inside a function is that function's
            for branch, body, case in _branches(node):
                header = self._header(node) + (self._case(case) if case is not None else [])
                self._collect(body, ({"kind": _kind(node), "header": header, "branch": branch},) + path, found,
                              ats)

    def _segment(self, part):
        return ast.get_source_segment(self.text, part) or ""

    def _case(self, case):
        """The pattern and the guard ("" without one) of the `case` a function lies in."""
        return [self._segment(case.pattern), self._segment(case.guard) if case.guard is not None else ""]

    def _header(self, node):
        segment = self._segment
        if isinstance(node, ast.ClassDef):
            # type parameters (`class A[T]:`) are of the header too, where the parser gives them
            return ([node.name] + [segment(p) for p in getattr(node, "type_params", ())]
                    + [segment(base) for base in node.bases] + [segment(k) for k in node.keywords])
        if isinstance(node, (ast.If, ast.While)):
            return [segment(node.test)]
        if isinstance(node, (ast.For, ast.AsyncFor)):
            return [segment(node.target), segment(node.iter)]
        if isinstance(node, (ast.With, ast.AsyncWith)):
            header = []
            for item in node.items:
                header.append(segment(item.context_expr))
                header.append(segment(item.optional_vars) if item.optional_vars is not None else "")
            return header
        if isinstance(node, _TRY):
            return [(segment(h.type) if h.type is not None else "") + (" as " + h.name if h.name else "")
                    for h in node.handlers]
        if isinstance(node, ast.Match):
            return [segment(node.subject)]
        return []


_TRY = (ast.Try, ast.TryStar)
_KINDS = ((ast.ClassDef, "class"), (ast.If, "if"), (ast.While, "while"), (ast.For, "for"),
          (ast.AsyncFor, "async for"), (ast.With, "with"), (ast.AsyncWith, "async with"), (ast.Try, "try"),
          (ast.TryStar, "try*"), (ast.Match, "match"))


def _kind(node):
    return next(name for cls, name in _KINDS if isinstance(node, cls))


def _branches(node):
    """(branch name, statements, the match case or None) of a compound statement that is not a function; nothing for
    any other statement. A case's pattern and guard join the header of its branch: the number alone does not tell two
    `match` statements apart."""
    if isinstance(node, ast.ClassDef):
        return [("body", node.body, None)]
    if isinstance(node, (ast.If, ast.While, ast.For, ast.AsyncFor)):
        return [("body", node.body, None), ("orelse", node.orelse, None)]
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return [("body", node.body, None)]
    if isinstance(node, _TRY):
        return ([("body", node.body, None)] + [("handler %d" % i, h.body, None) for i, h in enumerate(node.handlers)]
                + [("orelse", node.orelse, None), ("finalbody", node.finalbody, None)])
    if isinstance(node, ast.Match):
        return [("case %d" % i, case.body, case) for i, case in enumerate(node.cases)]
    return []


class Snapshot:
    """The snapshot of a run (`root`, its `src/`) and the run's working directory in it (`workdir`, "" for the root):
    the files a mutant's `file` names, read without following a link."""

    def __init__(self, root, workdir=""):
        self.root = root
        self.workdir = workdir or ""
        self._sources = {}

    def tree_path(self, file):
        """The path in the snapshot (POSIX, from its root) of a mutant's `file`, which is relative to the working
        directory; None for a path that is absolute or goes up."""
        if not file or file.startswith("/"):
            return None
        parts = [p for p in self.workdir.split("/") + file.split("/") if p not in ("", ".")]
        if not parts or ".." in parts:
            return None
        return "/".join(parts)

    def text(self, tree):
        """The text of the regular file at `tree`, decoded as UTF-8; None when it is not there, is a link (or lies
        below one), is not a regular file or is not UTF-8, and when `tree` is not a path in the snapshot as
        `tree_path` gives one (absolute, empty, with an empty part, `.` or `..`)."""
        if not _in_snapshot(tree):
            return None
        try:
            with links.Tree(self.root) as walk:
                fd = walk.open(tree.split("/"))
        except (links.Changed, OSError):
            return None
        try:
            with os.fdopen(fd, "rb") as handle:
                data = handle.read()
        except OSError:
            return None
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def source(self, tree):
        """The Source of the file at `tree` (read once), or None as `text`."""
        if tree not in self._sources:
            text = self.text(tree)
            self._sources[tree] = Source(text) if text is not None else None
        return self._sources[tree]


def _in_snapshot(tree):
    """Whether `tree` is a path in the snapshot: relative, POSIX, every part a name."""
    return isinstance(tree, str) and bool(tree) and all(part not in ("", ".", "..") for part in tree.split("/"))


def fingerprint(snapshot, file, change, replacement, mutator, scope=None, python=False, tool_lines=None):
    """The adapter's part of a mutant's fingerprint, or None when the mutant cannot have one.

    `file` is the mutant's `file` (relative to the run's working directory); `change` a Span or a Hunk; `replacement`
    the exact replacement ("" for a deletion, None when not known); `scope` the tool's scope of the mutant, if it has
    one; `python` asks for the Python function area; `tool_lines`, when given, are the tool's text of the lines from
    the change's first line to its last, checked against the snapshot.

    None when: the replacement is not known; the file is not in the snapshot (or is a link); the change does not lie
    in the file; the tool's text differs from the snapshot's; there is no binding area."""
    if replacement is None:
        return None
    tree = snapshot.tree_path(file)
    source = snapshot.source(tree) if tree is not None else None
    if source is None:
        return None
    if isinstance(change, Hunk):
        found = source.hunk(change)
        if found is None:
            return None
        text, first, last, gaps = found
    else:
        text = source.fragment(change)
        if text is None:
            return None
        first, last, gaps = change.start[0], change.end[0], []
    if tool_lines is not None and (len(tool_lines) != last - first + 1 or not source.matches(first, tool_lines)):
        return None
    area = source.area(first, last, python)
    if area is None:
        return None
    if isinstance(change, Hunk):
        position = {"line": first - area.first, "whole_lines": True}
    else:
        position = {"line": first - area.first, "start": change.start[1], "end": change.end[1]}
    found_area = {"kind": area.kind, "digest": area.digest}
    if area.path is not None:
        found_area["path"] = area.path
    return {"format": FORMAT, "scope": scope, "mutator": mutator, "area": found_area, "position": position,
            "fragment": stored(text), "gaps": gaps, "replacement": stored(replacement), "tree": tree}
