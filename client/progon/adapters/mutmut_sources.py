"""Runs inside the runner, in mutmut's working directory, before `mutmut run`, on the interpreter of the `mutmut`
launcher: the files mutmut mutates, as mutmut itself walks them (`mutmut.utils.file_utils.walk_mutatable_files`, mutmut
3.8.1 to 3.10.0), whose `mutants/<file>.meta` are its per-file data.

Usage: python3 <scratch>/mutmut_sources.py
Prints a JSON list of the workdir-relative paths; anything that stops the walk is Python's traceback on stderr, exit 1.

It runs as a file outside the project, never as `python -c`: the first directory on sys.path is then this file's, not
the working directory, so a module of the project named `mutmut` does not take the place of the mutmut the launcher
runs. The working directory stays mutmut's, where it reads its configuration.
"""

import json
import sys


def main():
    from mutmut.utils.file_utils import walk_mutatable_files
    json.dump(sorted(str(path) for path in walk_mutatable_files()), sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
