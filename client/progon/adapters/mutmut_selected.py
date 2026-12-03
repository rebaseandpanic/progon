"""Runs inside the runner, in mutmut's working directory, once mutmut has generated its mutants: what its counter
counts outside the mutants `mutmut run <arguments>` measures.

Usage: python3 mutmut_selected.py <JSON file with the arguments of `mutmut run`> <total of mutmut's first counter line>
Prints one line `<selected> <done outside> <survived outside>`, or nothing and exits 1 when it cannot be told
(problems on stderr, one line).

mutmut's counter (`done/total`, mutmut 3.8.1 to 3.10.0: `print_stats`) counts every mutant of every file it mutated:
`done` the mutants with an exit code, `total` all, the survived ones by its own status table. A run with name patterns
measures only the mutants they select and writes no other exit code while it runs, so `done` and `survived` less the
fixed counts outside the selection, over the selection's size, are the run's own counter.

Everything comes from mutmut's own code, as `mutmut run` does it: the patterns are what its `run` command parses from
the arguments (its options and their values left out), and the mutants are its `collect_source_file_mutation_data`
(the per-file data of the files it mutates, in its mutants directory, filtered as it filters). mutmut rewrites a file's
data in place while it runs: data read half-written is read again.
"""

import json
import sys
import time
from pathlib import Path

ATTEMPTS = 50  # reads of mutmut's data, a tenth of a second apart, before it counts as unreadable
PAUSE = 0.1


class NoCount(Exception):
    """The counts cannot be told."""


def counts(arguments, total, mutmut, sleep=time.sleep):
    """(selected, done outside, survived outside) for `mutmut run <arguments>`, whose counter's total was `total`.
    `mutmut` gives `patterns(arguments)`, `collect(patterns)` → (selected [(data, name, exit code)], {path: data with
    exit_code_by_key}) and `survived(exit code)`.

    The data is taken only when it holds `total` mutants, as mutmut's counter counted them: mutmut 3.8.1 fails on a
    file read while mutmut rewrote it, 3.9.0 and 3.10.0 load it as one without mutants (`SourceFileMutationData.load`
    takes a decoding error for no data). Either is read again, up to ATTEMPTS times."""
    patterns = mutmut.patterns(arguments)
    if not patterns:
        raise NoCount("no name patterns: mutmut measures every mutant, its own total is the run's")
    attempt, selected, by_path = 1, [], {}
    while True:
        try:
            selected, by_path = mutmut.collect(patterns)
            problem = _whole(by_path, total)
        except ValueError as exc:  # json's decoding error: a file read while mutmut rewrote it
            problem = str(exc)
        if problem is None:
            break
        if attempt == ATTEMPTS:
            raise NoCount("mutmut's data stayed unreadable: %s" % problem)
        attempt += 1
        sleep(PAUSE)
    chosen = {name for _, name, _ in selected}
    done = survived = 0
    for data in by_path.values():
        for name, code in data.exit_code_by_key.items():
            if name in chosen or code is None:
                continue
            done += 1
            survived += mutmut.survived(code)
    if not chosen:
        raise NoCount("the patterns select no mutant")
    return len(chosen), done, survived


def _whole(by_path, total):
    """None when every file's data is a mapping and they hold `total` mutants together, else what is wrong; data that
    is no mapping stops the count."""
    for data in by_path.values():
        if not isinstance(data.exit_code_by_key, dict):
            raise NoCount("exit_code_by_key of %s is not a mapping" % getattr(data, "path", "a file"))
    found = sum(len(data.exit_code_by_key) for data in by_path.values())
    return None if found == total else "%d mutants read, mutmut counted %d" % (found, total)


class Mutmut:
    """The installed mutmut's own functions (mutmut 3.8.1 to 3.10.0)."""

    def __init__(self):
        from mutmut import __main__ as main
        from mutmut.stats import status_by_exit_code
        self.main, self.status = main, status_by_exit_code

    def patterns(self, arguments):
        return list(self.main.run.make_context("run", list(arguments)).params["mutant_names"])

    def collect(self, patterns):
        try:
            return self.main.collect_source_file_mutation_data(mutant_names=patterns)
        except AssertionError:
            # mutmut's own "nothing matches": the run stops there too, unless the data of the selected mutants was
            # read while mutmut rewrote it (3.9.0, 3.10.0 load it as empty), so it is read again as such data is
            raise ValueError("the patterns select no mutant") from None

    def survived(self, code):
        return int(self.status[code] == "survived")


def main(argv):
    try:
        arguments = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        print("%d %d %d" % counts(arguments, int(argv[2]), Mutmut()))
    except Exception as exc:  # whatever stops the count leaves mutmut's own counter, with one line why
        print("mutmut_selected: %s: %s" % (exc.__class__.__name__, exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
