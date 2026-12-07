"""Runs inside the runner, in mutmut's working directory: the place of every measured mutant.

Usage: python3 mutmut_locate.py <`mutmut results --all true` output>
Prints {"<mutant name>": {"file": ..., "line": ..., "replacement": ..., "source": ..., "hunk": ..., "diff": ...,
"code": ...}} as
JSON, one entry for every measured mutant (every status but not checked); a mutant whose line cannot be told has its
file, no line, and its reason under "unlocated". Problems go to stderr, one line each.

Usage while mutmut runs: python3 mutmut_locate.py --live <file> [<sources>]
Adds to <file> (the same JSON, kept whole: written aside, then renamed over it, after each entry) the entry of every
survived, untested or timed-out mutant mutmut's per-file data gives an exit code of so far and <file> has no whole
entry of yet (a line and a diff: a lookup that failed is tried again), with its exit code as "code". <sources>: the
JSON list of the files mutmut mutates; only their .meta are read when it is whole. The runner
calls it every LIVE_SECONDS during `mutmut run` and once more when a stop ends the run: a run stopped before `mutmut
results` (its timeout, a cancel) keeps the place and the diff of the undetected mutants measured until then.

"diff", of a survived, untested or timed-out mutant: the whole diff mutmut gives for it, from its `--- ` line, as it
is. `mutants/` does not outlive the run, so the run is the one time it can be had.

"hunk", the material of the mutant's fingerprint, of every measured mutant whose diff is one hunk that changes one
stretch of the function: {"first": the file line of the first original line it changes, "lines": the file's lines
from there to the last one it changes, unchanged ones between them included, "changed": for each of those lines
whether it changes, "new": the lines that stand in their place, indented as the file is}. A mutant whose diff is not
that has no "hunk" and its reason under "unhunked". The column is not used (mutmut 3.8 has none).

Where it comes from:
- the file: mutmut's per-file data (`<mutants dir>/<file>.meta`, plain JSON, its `exit_code_by_key`), which names the
  source file of each mutant;
- the line: the same data's `source_span_by_key` (mutmut 3.9: the span of source code the mutant changes, lines
  1-based); without it (mutmut 3.8), the diff `mutmut show` prints, whose hunk lines are found in the source file
  within the function the mutant belongs to (a top-level function, or a method of a top-level class; a nested
  function is part of the function it is in);
- the replacement of a survived, untested or timed-out mutant: that diff;
- the hunk of every measured mutant, killed ones included: that diff, placed in the source as the line is.

The diff comes from mutmut's own `get_diff_for_mutant` (mutmut 3.8 to 3.10), in this one process; where that is not
there or fails for a mutant, from `mutmut show` for that mutant.
"""

import ast
import json
import os
import posixpath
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
# The exit codes of a .meta's `exit_code_by_key` that are those statuses, as mutmut 3.8.1 to 3.10.0 map them
# (`status_by_exit_code`, mutmut/stats.py): 0 survived; 5, 33 no tests; 36, -24, 24, 152, 255 timeout.
UNDETECTED_CODES = {0: "survived", 5: "no tests", 33: "no tests", 36: "timeout", -24: "timeout", 24: "timeout",
                    152: "timeout", 255: "timeout"}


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


def repeated(results):
    """The names `mutmut results` lists more than once (one row per file: two files that make one name)."""
    seen, twice = set(), set()
    for line in Path(results).read_text(errors="replace").splitlines():
        name, sep, _ = line.strip().rpartition(": ")
        if sep and name:
            (twice if name in seen else seen).add(name)
    return twice


def mutant_data(directory, own=None):
    """{name: (source file, span or None)} and {name: exit code} from mutmut's per-file data, and the problems
    reading it. A file mutmut is rewriting while it is read (it does not write it atomically) is one problem, and
    none of its mutants. `own`: the files mutmut mutates, when known: a .meta of another file (one of the project's
    that mutmut copied into its directory) is not read. A name two files give, of two sources or two exit codes, has
    neither a place nor a code: which mutant it is cannot be told; such names are the fourth value."""
    data, codes, problems, clash = {}, {}, [], set()
    for meta in sorted(Path(directory).rglob("*.meta")):
        source = meta.relative_to(directory).as_posix()[:-len(".meta")]
        if own is not None and source not in own:
            continue
        try:
            document = json.loads(meta.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise ValueError("not mutmut's data (not a JSON object)")
            spans = document.get("source_span_by_key") or {}
            found = document.get("exit_code_by_key") or {}
            if not isinstance(spans, dict) or not isinstance(found, dict):
                # a .meta of the project's own that mutmut copied into its directory: none of its mutants
                raise ValueError("not mutmut's data (its exit codes or spans are not a mapping)")
        except (OSError, ValueError) as exc:
            problems.append("%s: %s: %s" % (meta, type(exc).__name__, exc))
            continue
        for name, code in found.items():
            if name in codes and (codes[name] != code or data[name][0] != source):
                clash.add(name)
            span = spans.get(name)
            data[name] = (source, span if isinstance(span, list) and span and isinstance(span[0], int) else None)
            codes[name] = code
    for name in sorted(clash):
        del codes[name]
        del data[name]  # which file's mutant it is cannot be told: none of its places is taken
        problems.append("%s: .meta files of two sources or two exit codes name it" % name)
    return data, codes, problems, clash


def own_sources(path):
    """The files mutmut mutates as the runner recorded them (a JSON list of paths, mutmut_sources.py), or None when
    they are not known: then every .meta is read."""
    try:
        listed = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(listed, list) or not all(isinstance(item, str) for item in listed):
        return None
    return {posixpath.normpath(item) for item in listed}


SHOW_TIMEOUT = 30  # seconds one `mutmut show` may take: a lookup that hangs must not hold the ones after it


def diffs(names, files, fallback=True):
    """{name: diff text} of `names` (`files`: their source files, where known), and {name: why there is none}.
    `fallback`: `mutmut show` for one mutmut's own lookup cannot give (without it, the reason is that)."""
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
        if not fallback:
            failed[name] = "mutmut's own lookup gave none"
            continue
        try:
            result = subprocess.run(["mutmut", "show", name], capture_output=True, text=True, check=False,
                                    timeout=SHOW_TIMEOUT)
        except subprocess.TimeoutExpired:
            failed[name] = "mutmut show: no answer in %d s" % SHOW_TIMEOUT
            continue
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


def hunk_top(name, hunk, lines, tree):
    """The file line of the first original line of `hunk` (first line, body), or a reason (str). The hunk counts from
    the first line of the function's text: its original lines (indentation left out: a method's diff is dedented)
    must stand right there in one definition of the name. When they stand at that offset in none (the text mutmut
    diffed starts elsewhere), the one place they stand in a definition at all; several places are no line, never the
    first."""
    start, body = hunk
    kept = [line for line in body if not line.startswith("+")]
    original = [line[1:].strip() for line in kept]
    if not any(line.startswith("-") for line in kept):
        return "the diff removes no line"

    def stands_at(top):
        return [text.strip() for text in lines[top - 1:top - 1 + len(original)]] == original

    spans = function_spans(tree, lines, name)
    exact = sorted({first + start - 1 for first, _ in spans if stands_at(first + start - 1)})
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return "the diff's lines stand at its offset in more than one definition of the function"
    places = sorted({top for first, last in spans for top in range(first, last - len(original) + 2) if stands_at(top)})
    if not places:
        return "the diff's lines are not in the function in the source file"
    if len(places) > 1:
        return "the diff's lines stand in more than one place of the function, none at its offset"
    return places[0]


def line_from_diff(name, hunks, lines, tree):
    """The file line of the first line the mutant removes (in the first hunk), or a reason (str)."""
    top = hunk_top(name, hunks[0], lines, tree)
    if isinstance(top, str):
        return top
    kept = [line for line in hunks[0][1] if not line.startswith("+")]
    return top + next(i for i, line in enumerate(kept) if line.startswith("-"))


def hunk_of(name, hunks, lines, tree):
    """The "hunk" entry of a mutant (see the module's text), or a reason (str) why it has none: a diff of more than
    one hunk, or whose added lines do not stand between its first and last removed one (one stretch changed), or
    that cannot be placed in the source."""
    if len(hunks) != 1:
        return "the diff has %d hunks" % len(hunks)
    top = hunk_top(name, hunks[0], lines, tree)
    if isinstance(top, str):
        return top
    body = hunks[0][1]
    marks = [i for i, line in enumerate(body) if line.startswith(("-", "+"))]
    stretch = body[marks[0]:marks[-1] + 1]  # from the first changed line to the last, either side
    original = [line for line in stretch if not line.startswith("+")]
    if not original[0].startswith("-") or not original[-1].startswith("-"):
        return "the diff adds lines apart from the lines it removes"  # its two sides are not one stretch
    first = top + sum(1 for line in body[:marks[0]] if not line.startswith("+"))
    file_lines = lines[first - 1:first - 1 + len(original)]
    indent = file_lines[0][:len(file_lines[0]) - len(original[0][1:])]
    if not file_lines[0].endswith(original[0][1:]) or [indent + line[1:] if line[1:] else line[1:]
                                                       for line in original] != file_lines:
        return "the diff's lines are not the source's, indentation included"
    new = [indent + line[1:] if line[1:] else "" for line in stretch if not line.startswith("-")]
    return {"first": first, "lines": file_lines, "changed": [line.startswith("-") for line in original], "new": new}


def kept_diff(diff):
    """The diff from its first `--- ` line (what mutmut writes above it is its own heading), every byte of it after."""
    if diff.startswith("--- "):
        return diff
    start = diff.find("\n--- ")
    return diff if start < 0 else diff[start + 1:]


def replacement_of(hunks):
    return next((line[1:].strip() for _, body in hunks[:1] for line in body if line.startswith("+")), None)


def main(results, sources=None):
    """The places of the mutants `mutmut results` gives (the file `results`); `sources`: the file of the files mutmut
    mutates (own_sources), as for --live: a .meta of any other file is not read."""
    statuses, twice = measured(results), repeated(results)
    data, codes, problems, clash = mutant_data(mutants_dir(), None if sources is None else own_sources(sources))
    # a name two files give (two rows of results.txt, or two .meta): mutmut's lookup by name takes the first file it
    # finds, so neither row's place nor change would be its own; such a name is not looked up
    for name in sorted(twice | clash):
        statuses.pop(name, None)
    located = locate(statuses, data, problems)
    # the exit code of each mutant's run as its file's .meta holds it now, at the end of this stage: a later mutmut
    # run in the same directory (the --baseline-without stage) rewrites those .meta
    for name, entry in located.items():
        if name in codes and isinstance(codes[name], int) and not isinstance(codes[name], bool):
            entry["code"] = codes[name]
    for problem in problems:
        print(problem, file=sys.stderr)
    json.dump(located, sys.stdout, indent=1, sort_keys=True)


def whole_entry(entry):
    """An entry of the --live file that has all a finished run gives an undetected mutant: its line and its diff."""
    return isinstance(entry, dict) and "line" in entry and "diff" in entry and "unlocated" not in entry


def better(new, old):
    """Whether the entry `new` places a mutant better than `old` (a lookup that failed before may succeed now)."""
    def rank(entry):
        return (whole_entry(entry), "diff" in entry, "line" in entry) if isinstance(entry, dict) else (False,) * 3
    return rank(new) > rank(old)


def live(out, sources=None):
    """The `--live` call (the module's text): the entries of the undetected mutants measured since the last call
    added to `out`, and those whose line or diff a call before could not have tried again. An entry also keeps the
    mutant's exit code (`code`), which tells its status where the .meta it came from is lost to the run's end. `out`
    is written after each mutant placed, so a stop that cuts the call keeps every one placed before; one that is not
    whole JSON of entries (none yet) is begun again. `sources`: the file of the files mutmut mutates (own_sources)."""
    path = Path(out)
    try:
        known = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    if not isinstance(known, dict):
        known = {}
    data, codes, problems, _ = mutant_data(mutants_dir(), None if sources is None else own_sources(sources))
    statuses = {name: UNDETECTED_CODES[code] for name, code in codes.items()
                if isinstance(code, int) and not isinstance(code, bool) and code in UNDETECTED_CODES
                and not whole_entry(known.get(name))}
    for problem in problems:
        print(problem, file=sys.stderr, flush=True)
    # The ones no take tried yet first: a lookup that failed before (and may fail again) does not hold them. First
    # every mutant by mutmut's own lookup (in the process, quick), then `mutmut show` (a process each, bounded by
    # SHOW_TIMEOUT) for the ones it gave no diff of: a stop's few seconds go to the quick ones first.
    order = sorted(statuses, key=lambda n: (n in known, n))
    for fallback in (False, True):
        for name in order:
            if whole_entry(known.get(name)):
                continue
            problems = []
            for found, entry in locate({name: statuses[name]}, data, problems, fallback).items():
                entry["code"] = codes[found]
                if "diff" not in entry and fallback:
                    problems.append("%s: no diff: %s" % (found, entry.get("unhunked") or entry.get("unlocated")
                                                         or "not found"))
                if found not in known or better(entry, known[found]):
                    known[found] = entry
                    part = path.with_name(path.name + ".part")
                    part.write_text(json.dumps(known, indent=1, sort_keys=True), encoding="utf-8")
                    os.replace(part, path)
            if fallback or "diff" in known.get(name, {}):
                for problem in problems:
                    print(problem, file=sys.stderr, flush=True)  # now: a stop that cuts the call keeps them


def locate(statuses, data, problems, fallback=True):
    """{name: entry} (the module's text) of the mutants `statuses` names ({name: status as `mutmut results` words
    it}), from mutmut's per-file data `data` (mutant_data); what goes wrong is appended to `problems`. `fallback`:
    as diffs."""
    files = {name: data[name][0] for name in statuses if name in data}
    # A diff of every measured mutant: its hunk, and where mutmut's data has no line, its line.
    found, failed = diffs(list(statuses), files, fallback)
    sources, located = {}, {}
    for name in sorted(statuses):
        file, span = data.get(name, (None, None))
        diff_file, hunks = parse(found[name]) if name in found else (None, [])
        file = file or diff_file
        entry = {}
        if file:
            entry["file"] = file
        # the summary's replacement as before: where mutmut's data has no line, and for the statuses it shows
        if hunks and (span is None or statuses[name] in WITH_REPLACEMENT):
            entry["replacement"] = replacement_of(hunks)
        if hunks and statuses[name] in WITH_REPLACEMENT:
            entry["diff"] = kept_diff(found[name])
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
        if lines is not None and hunks:
            hunk = hunk_of(name, hunks, lines, sources[file][1])
            if isinstance(hunk, str):
                entry["unhunked"] = hunk
            else:
                entry["hunk"] = hunk
        elif file:
            entry["unhunked"] = failed.get(name) or ("no diff" if lines is not None else sources[file])
        located[name] = entry
    return located


if __name__ == "__main__":
    if sys.argv[1:2] == ["--live"]:
        live(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
    else:
        main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
