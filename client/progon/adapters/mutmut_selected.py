"""Runs inside the runner, in mutmut's working directory, once mutmut has generated its mutants: how many mutants
`mutmut run <patterns>` measures.

Usage: python3 mutmut_selected.py <JSON file with the list of patterns>
Prints the number, or nothing and exits 1 when it cannot be told (problems on stderr, one line).

mutmut 3.8's counter (`done/total`) counts every mutant of every file it mutated, also those the patterns leave out
(they stay "not checked"); it selects the keys of `exit_code_by_key` in `mutants/<file>.meta` that equal a pattern or
match it with fnmatch (`collect_source_file_mutation_data`). This counts them the same way. mutmut rewrites a .meta in
place while it runs: a file read half-written is read again.
"""

import fnmatch
import json
import sys
import time
from pathlib import Path

ATTEMPTS = 50  # reads of one .meta, a tenth of a second apart, before it counts as unreadable
PAUSE = 0.1


def keys(path):
    attempt = 1
    while True:
        try:
            return json.loads(path.read_text(encoding="utf-8"))["exit_code_by_key"]
        except ValueError:
            if attempt == ATTEMPTS:
                raise
            attempt += 1
            time.sleep(PAUSE)


def selected(patterns, root):
    """The number of mutants `patterns` select among the .meta files under `root`; ValueError when there is none
    (mutmut has generated nothing there, or this is not its directory)."""
    metas = sorted(Path(root).rglob("*.meta"))
    if not metas:
        raise ValueError("no mutmut .meta file under %s" % Path(root).resolve())
    return sum(1 for meta in metas for key in keys(meta)
               if key in patterns or any(fnmatch.fnmatch(key, pattern) for pattern in patterns))


def main(argv):
    try:
        patterns = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        print(selected(patterns, "mutants"))
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        print("mutmut_selected: %s: %s" % (exc.__class__.__name__, exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
