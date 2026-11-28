"""Robot Framework listener (API 3) that progon runs with `--listener`: one line per test result on stdout.

The console runs `--console quiet`, so these lines are the stream: `PROGON-ROBOT-TEST <status> <suite> <test>`
when a test ends and `PROGON-ROBOT-SUITE <suite>` when a suite that holds tests ends, tab-separated, with the
suite's full name. robot_progress.awk turns them into progon's counts and failures. A tab or line break in a
name is written as a space.
"""

import sys

ROBOT_LISTENER_API_VERSION = 3


def _clean(text):
    return " ".join(str(text).replace("\t", " ").splitlines())


def _write(*fields):
    sys.__stdout__.write("\t".join(_clean(f) for f in fields) + "\n")
    sys.__stdout__.flush()


def end_test(data, result):
    _write("PROGON-ROBOT-TEST", result.status, result.parent.full_name if hasattr(result.parent, "full_name")
           else result.parent.longname, result.name)


def end_suite(data, result):
    if result.tests:
        _write("PROGON-ROBOT-SUITE", result.full_name if hasattr(result, "full_name") else result.longname)
