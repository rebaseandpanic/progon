"""Runs inside the runner, in mutmut's working directory: the place of every measured mutant.

Usage: python3 mutmut_locate.py <`mutmut results --all true` output>
Prints {"<mutant name>": {"file": ..., "line": ..., "replacement": ..., "source": ...}} as JSON, one entry for every
measured mutant (every status but not checked); a mutant whose line cannot be told has its file, no line, and its
reason under "unlocated". Problems go to stderr, one line each.

Where it comes from:
- the file: mutmut's per-file data (`<mutants dir>/<file>.meta`, plain JSON, its `exit_code_by_key`), which names the
  source file of each mutant;
- the line: the same data's `source_span_by_key` (mutmut 3.9: the span of source code the mutant changes, lines
  1-based); without it (mutmut 3.8), the diff `mutmut show` prints, whose hunk lines are found in the source file
  within the function the mutant belongs to (a top-level function, or a method of a top-level class; a nested
  function is part of the function it is in);
- the replacement of a survived, untested or timed-out mutant: that diff.

The diff comes from mutmut's own `get_diff_for_mutant` (mutmut 3.8 and 3.9), in this one process; where that is not
there or fails for a mutant, from `mutmut show` for that mutant.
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
WITH_REPLACEMENT = ("survived", "no tests", "timeout")  # the statuses the summary shows the replacement of


def measured(results):
    """{name: status} of the mutants `mutmut results --all true` lists with a status other than not checked."""
    found = {}
    for line in Path(results).read_text(errors="replace").splitlines():
        name, sep, status = line.strip().rpartition(": ")
        if sep and name and status != NOT_MEASURED:
            found[name] = status
    return found


def mutants_dir():
    try:
        from mutmut.configuration import get_mutants_dir
        return Path(get_mutants_dir())
    except Exception:  # noqa: BLE001 - mutmut 3.8 has no such setting; its directory is `mutants`
        return Path("mutants")


def mutant_data(directory):
    """{name: (source file, span or None)} from mutmut's per-file data, and the problems reading it."""
    data, problems = {}, []
    for meta in sorted(Path(directory).rglob("*.meta")):
        source = meta.relative_to(directory).as_posix()[:-len(".meta")]
        try:
            document = json.loads(meta.read_text(encoding="utf-8"))
            spans = document.get("source_span_by_key") or {}
            for name in document.get("exit_code_by_key") or {}:
                span = spans.get(name)
                data[name] = (source, span if isinstance(span, list) and span and isinstance(span[0], int)
                              else None)
        except (OSError, ValueError, AttributeError) as exc:
            problems.append("%s: %s: %s" % (meta, type(exc).__name__, exc))
    return data, problems


def diffs(names, files):
    """{name: diff text} of `names` (`files`: their source files, where known), and {name: why there is none}."""
    found, failed = {}, {}
    try:
        from mutmut.mutation.diff_apply import get_diff_for_mutant
    except Exception:  # noqa: BLE001 - not this mutmut, or not importable: `mutmut show` gives the same diff
        get_diff_for_mutant = None
    for name in names:
        if get_diff_for_mutant is not None:
            try:
                found[name] = get_diff_for_mutant(name, path=files[name]) if name in files \
                    else get_diff_for_mutant(name)
                continue
            except Exception:  # noqa: BLE001 - one mutant's diff; `mutmut show` may still give it
                pass
        try:
            result = subprocess.run(["mutmut", "show", name], capture_output=True, text=True, check=False)
        except OSError as exc:
            failed[name] = "mutmut show: %s" % exc
            continue
        if result.returncode == 0 and "@@" in result.stdout:
            found[name] = result.stdout
        else:
            failed[name] = "mutmut show: exit %d" % result.returncode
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


def function_spans(tree, lines, name):
    """[(first line, last line)] of every definition the mutant name may mean (`x_f` a top-level function, `xǁCǁm`
    the method m of the top-level class C; one name may be defined more than once, as with `@overload`), each from
    the first line of the text mutmut diffs (the comments right above it, which mutmut keeps with the function; the
    blank lines above them it strips) to its last line."""
    function = name.rpartition(".")[2].split("__mutmut_")[0]
    if function.startswith("xǁ"):
        _, class_name, method = function.split("ǁ", 2)
        bodies = [n.body for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name]
    else:
        method = function[2:] if function.startswith("x_") else function
        bodies = [tree.body]
    spans = []
    for body in bodies:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == method:
                first = min([node.lineno] + [d.lineno for d in node.decorator_list])
                while first > 1 and (not lines[first - 2].strip() or lines[first - 2].lstrip().startswith("#")):
                    first -= 1
                while not lines[first - 1].strip():
                    first += 1  # mutmut strips the leading blank lines of the function's text
                spans.append((first, node.end_lineno))
    return spans


def line_from_diff(name, hunks, lines, tree):
    """The file line of the first line the mutant removes, or a reason (str). The hunk counts from the first line of
    the function's text: its original lines (indentation left out: a method's diff is dedented) must stand right
    there in one definition of the name. When they stand at that offset in none (the text mutmut diffed starts
    elsewhere), the one place they stand in a definition at all; several places are no line, never the first."""
    start, body = hunks[0]
    kept = [line for line in body if not line.startswith("+")]
    original = [line[1:].strip() for line in kept]
    index = next((i for i, line in enumerate(kept) if line.startswith("-")), None)
    if index is None or not original:
        return "the diff removes no line"
    def stands_at(top):
        return [text.strip() for text in lines[top - 1:top - 1 + len(original)]] == original

    spans = function_spans(tree, lines, name)
    exact = sorted({first + start - 1 for first, _ in spans if stands_at(first + start - 1)})
    if len(exact) == 1:
        return exact[0] + index
    if len(exact) > 1:
        return "the diff's lines stand at its offset in more than one definition of the function"
    places = sorted({top for first, last in spans for top in range(first, last - len(original) + 2) if stands_at(top)})
    if not places:
        return "the diff's lines are not in the function in the source file"
    if len(places) > 1:
        return "the diff's lines stand in more than one place of the function, none at its offset"
    return places[0] + index


def replacement_of(hunks):
    return next((line[1:].strip() for _, body in hunks[:1] for line in body if line.startswith("+")), None)


def main(results):
    statuses = measured(results)
    data, problems = mutant_data(mutants_dir())
    files = {name: data[name][0] for name in statuses if name in data}
    # A diff where the line is not in mutmut's data, and for the statuses the summary shows the replacement of.
    wanted = [n for n in statuses if data.get(n, (None, None))[1] is None or statuses[n] in WITH_REPLACEMENT]
    found, failed = diffs(wanted, files)
    sources, located = {}, {}
    for name in sorted(statuses):
        file, span = data.get(name, (None, None))
        diff_file, hunks = parse(found[name]) if name in found else (None, [])
        file = file or diff_file
        entry = {}
        if file:
            entry["file"] = file
        if hunks:
            entry["replacement"] = replacement_of(hunks)
        if file and file not in sources:
            try:
                text = Path(file).read_text(errors="replace")
                sources[file] = (text.splitlines(), ast.parse(text))
            except (OSError, SyntaxError, ValueError) as exc:
                sources[file] = "%s: %s" % (type(exc).__name__, exc)
        lines = sources[file][0] if file and not isinstance(sources[file], str) else None
        if span is not None:
            line = span[0]
        elif not file:
            line = failed.get(name) or "not in mutmut's data, and no diff"
        elif lines is None:
            line = sources[file]
        elif not hunks:
            line = failed.get(name) or "no diff"
        else:
            line = line_from_diff(name, hunks, lines, sources[file][1])
        if isinstance(line, str):
            entry["unlocated"] = line
            problems.append("%s: %s" % (name, line))
        else:
            entry["line"] = line
            if lines and 0 < line <= len(lines):
                entry["source"] = lines[line - 1].strip()
        located[name] = entry
    for problem in problems:
        print(problem, file=sys.stderr)
    json.dump(located, sys.stdout, indent=1, sort_keys=True)


if __name__ == "__main__":
    main(sys.argv[1])
