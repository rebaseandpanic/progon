"""Runs inside the runner, in mutmut's working directory: the place of every measured mutant.

Usage: python3 mutmut_locate.py <`mutmut results --all true` output>
Prints {"<mutant name>": {"file": ..., "line": ..., "replacement": ..., "source": ...}} as JSON; a mutant whose
place cannot be told is printed to stderr with the reason.

Each mutant's diff is the one `mutmut show` prints: mutmut's own `get_diff_for_mutant` (mutmut 3.8 and 3.9), called
in this one process for every mutant instead of one `mutmut show` process each; with a mutmut without it, `mutmut
show` per mutant. The diff covers one function (a top-level function, or a method of a top-level class; a nested
function is part of the function it is in), and its hunk counts from that function. The hunk's original lines are
found in the source file within that function (the class and method the mutant's name gives), which gives the line
in the file.
"""

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

# The directory of this script is not where `mutmut` comes from (next to it may lie a file of that name).
if sys.path and sys.path[0] == os.path.dirname(os.path.abspath(__file__)):
    sys.path.pop(0)

HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")
NOT_MEASURED = "not checked"


def measured(results):
    """The names of the mutants `mutmut results --all true` lists with a status other than not checked."""
    names = []
    for line in Path(results).read_text(errors="replace").splitlines():
        name, sep, status = line.strip().rpartition(": ")
        if sep and name and status != NOT_MEASURED:
            names.append(name)
    return names


def diffs(names):
    """{name: diff text}, and {name: why there is none}."""
    found, failed = {}, {}
    try:
        from mutmut.mutation.data import SourceFileMutationData
        from mutmut.mutation.diff_apply import get_diff_for_mutant
        from mutmut.utils.file_utils import walk_mutatable_files
    except ImportError:
        for name in names:
            try:
                result = subprocess.run(["mutmut", "show", name], capture_output=True, text=True, check=False)
            except OSError as exc:
                failed[name] = "mutmut show: %s" % exc
                continue
            if result.returncode == 0:
                found[name] = result.stdout
            else:
                failed[name] = "mutmut show: exit %d" % result.returncode
        return found, failed
    wanted = set(names)
    for path in walk_mutatable_files():
        data = SourceFileMutationData(path=path)
        try:
            data.load()
        except (OSError, ValueError, KeyError):
            continue  # a file mutmut has no mutants of
        for name in data.exit_code_by_key:
            if name in wanted:
                try:
                    found[name] = get_diff_for_mutant(name, path=data.path)
                except Exception as exc:  # noqa: BLE001 - one mutant's place, not the run
                    failed[name] = "%s: %s" % (type(exc).__name__, exc)
    for name in wanted - set(found) - set(failed):
        failed[name] = "not in mutmut's mutant data"
    return found, failed


def parse(diff):
    """(file, [(first original line of the hunk, its lines)]) of a unified diff of one function."""
    file, hunks = None, []
    for line in diff.splitlines():
        if line.startswith("--- ") and file is None:
            file = line[4:].strip()
            continue
        if line.startswith(("+++ ", "--- ", "# ")):
            continue
        match = HUNK.match(line)
        if match:
            hunks.append((int(match.group(1)), []))
        elif hunks:
            hunks[-1][1].append(line)
    return file, hunks


def function_span(tree, name):
    """(first line with decorators, last line) of the function a mutant name holds: `x_f` a top-level function,
    `xǁCǁm` the method m of the top-level class C."""
    function = name.rpartition(".")[2].split("__mutmut_")[0]
    if function.startswith("xǁ"):
        _, class_name, method = function.split("ǁ", 2)
    else:
        class_name, method = None, function[2:] if function.startswith("x_") else function
    for node in tree.body:
        if class_name is None and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method:
            return min([node.lineno] + [d.lineno for d in node.decorator_list]), node.end_lineno
        if class_name is not None and isinstance(node, ast.ClassDef) and node.name == class_name:
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == method:
                    return min([child.lineno] + [d.lineno for d in child.decorator_list]), child.end_lineno
    return None


def locate(name, diff, sources):
    """{"file", "line", "replacement", "source"} of one mutant, or a reason (str)."""
    file, hunks = parse(diff)
    if not file or not hunks:
        return "no diff"
    if file not in sources:
        try:
            text = Path(file).read_text(errors="replace")
            sources[file] = (text.splitlines(), ast.parse(text))
        except (OSError, SyntaxError, ValueError) as exc:
            sources[file] = "%s: %s" % (type(exc).__name__, exc)
    if isinstance(sources[file], str):
        return sources[file]
    lines, tree = sources[file]
    span = function_span(tree, name)
    if span is None:
        return "no function of %s in %s" % (name, file)
    first, last = span
    start, body = hunks[0]
    original = [line[1:] for line in body if not line.startswith("+")]
    index, kept = None, 0  # the first removed line, among the original ones
    for line in body:
        if line.startswith("-"):
            index = kept
            break
        if not line.startswith("+"):
            kept += 1
    replacement = next((line[1:].strip() for line in body if line.startswith("+")), None)
    # Where the hunk's original lines stand in the function as the file has it (a method's diff is dedented, so
    # indentation is left out of the comparison); else count from the function.
    at = None
    for top in range(first, last - len(original) + 2):
        if [text.strip() for text in lines[top - 1:top - 1 + len(original)]] == [text.strip() for text in original]:
            at = top
            break
    if at is None:
        at = first + start - 1
    line = at + (index if index is not None else 0)
    entry = {"file": file, "line": line, "replacement": replacement}
    if 0 < line <= len(lines):
        entry["source"] = lines[line - 1].strip()
    return entry


def main(results):
    found, failed = diffs(measured(results))
    located, sources = {}, {}
    for name in sorted(found):
        entry = locate(name, found[name], sources)
        if isinstance(entry, str):
            failed[name] = entry
        else:
            located[name] = entry
    for name in sorted(failed):
        print("%s: %s" % (name, failed[name]), file=sys.stderr)
    json.dump(located, sys.stdout, indent=1, sort_keys=True)


if __name__ == "__main__":
    main(sys.argv[1])
