"""Runs inside the runner: mutmut `show` diffs → file, line and replacement per mutant.

Usage: python3 mutmut_locate.py <directory of <name>.diff files>
Prints {"<mutant name>": {"file": ..., "line": ..., "replacement": ...}} as JSON.

A `mutmut show` diff covers one function; its hunk lines count from that
function's first line. The function is found with ast by name: the part of
the mutant name after `x_` and before `__mutmut_`, the last `ǁ`-separated
component for a method.
"""

import ast
import json
import re
import sys
from pathlib import Path

HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+\d+(?:,\d+)? @@")


def function_line(source, name):
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            first = min([node.lineno] + [d.lineno for d in node.decorator_list])
            return first
    return None


def locate(diff):
    lines = diff.splitlines()
    file = None
    for line in lines:
        if line.startswith("--- "):
            file = line[4:].strip()
            break
    hunk_start = None
    offset = 0
    removed = None
    added = None
    for line in lines:
        match = HUNK.match(line)
        if match:
            hunk_start = int(match.group(1))
            offset = 0
            continue
        if hunk_start is None or line.startswith(("--- ", "+++ ")):
            continue
        if line.startswith("-") and removed is None:
            removed = hunk_start + offset
        if line.startswith("+") and added is None:
            added = line[1:].strip()
        if not line.startswith("+"):
            offset += 1
    return file, removed, added


def main(directory):
    result = {}
    for path in sorted(Path(directory).glob("*.diff")):
        name = path.name[:-len(".diff")]
        file, relative, replacement = locate(path.read_text(errors="replace"))
        entry = {"file": file, "replacement": replacement}
        function = name.split("__mutmut_")[0].rsplit(".", 1)[-1]
        function = function.split("ǁ")[-1]
        if function.startswith("x_"):
            function = function[2:]
        if file and relative and Path(file).is_file():
            text = Path(file).read_text(errors="replace")
            first = function_line(text, function)
            if first:
                entry["line"] = first + relative - 1
                lines = text.splitlines()
                if entry["line"] <= len(lines):
                    entry["source"] = lines[entry["line"] - 1].strip()
        result[name] = entry
    json.dump(result, sys.stdout, indent=1, sort_keys=True)


if __name__ == "__main__":
    main(sys.argv[1])
