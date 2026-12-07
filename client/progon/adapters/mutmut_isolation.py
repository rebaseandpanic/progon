"""Runs inside the runner, in mutmut's working directory, after the run's preparation and before `mutmut run`, on the
interpreter of the `mutmut` launcher: the process isolation mutmut runs its mutants with, as its own config gives it
(`mutmut.configuration.config().process_isolation`, mutmut 3.8.1 to 3.10.0), so a `prepare` that writes the config
counts.

Usage: python3 <scratch>/mutmut_isolation.py
Prints the value (`fork`, `forkserver`, `spawn`); anything that stops it is Python's traceback on stderr, exit 1.

It runs as a file outside the project, never as `python -c`: the first directory on sys.path is then this file's, not
the working directory, so a module of the project named `mutmut` does not take the place of the mutmut the launcher
runs. The working directory stays mutmut's, where it reads its configuration.
"""

import sys


def main():
    from mutmut.configuration import config
    value = config().process_isolation
    print(getattr(value, "value", value))
    return 0


if __name__ == "__main__":
    sys.exit(main())
