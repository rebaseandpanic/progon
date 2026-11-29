"""progon's unittest runner: unittest as `python -m unittest` runs it (`discover ...` or test names), or a test file as
`python FILE` runs it (`--file FILE ...`), with the same output, and with a result that also writes each failure's
exception, as unittest holds it before formatting it, to $PROGON_UNITTEST_FACTS (JSON lines): the test's id, the
exception's own lines (`traceback.format_exception_only`; an exception group's members below its line) and the frames
of its traceback that unittest shows (not its own), each with its absolute path. Recording a fact never changes the
run: one that cannot be made or written is left out. A file whose tests run with a runner of their own writes none.
"""
import builtins
import json
import os
import runpy
import sys
import traceback
import unittest

FACTS = os.environ.get("PROGON_UNITTEST_FACTS")
FILE = os.environ.get("PROGON_UNITTEST_FILE", "")
GROUP = getattr(builtins, "BaseExceptionGroup", ())  # Python 3.11


def _fact(test, err):
    """The failure's record, or None: whatever goes wrong here leaves the run as unittest would have it."""
    kind, value, tb = err
    frames = []
    while tb is not None:
        if "__unittest" not in tb.tb_frame.f_globals:  # unittest's own frames, which it leaves out too
            # absolute: a relative file name is relative to the directory the tests run in
            frames.append([os.path.abspath(tb.tb_frame.f_code.co_filename), tb.tb_lineno])
        tb = tb.tb_next
    message = "".join(traceback.format_exception_only(kind, value)).rstrip("\n")
    if isinstance(value, GROUP):  # its members below its line
        for member in value.exceptions:
            message += "\n" + "".join("  " + line for line in
                                      traceback.format_exception_only(type(member), member)).rstrip("\n")
    return {"file": os.path.normpath(FILE) if FILE else "", "id": test.id(), "message": message, "frames": frames}


class FactsResult(unittest.TextTestResult):
    def _record(self, test, err):
        # never in the way of the tests: any failure to read or write a fact leaves it out, and the adapter reads
        # that failure from the text instead
        if not FACTS or err is None:
            return
        try:
            line = json.dumps(_fact(test, err))
            with open(FACTS, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:
            pass

    def addFailure(self, test, err):
        self._record(test, err)
        super().addFailure(test, err)

    def addError(self, test, err):
        self._record(test, err)
        super().addError(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self._record(subtest, err)
        super().addSubTest(test, subtest, err)


unittest.TextTestRunner.resultclass = FactsResult

if len(sys.argv) > 2 and sys.argv[1] == "--file":
    path = sys.argv[2]
    sys.argv = [path] + sys.argv[3:]
    sys.path[0] = os.path.dirname(os.path.abspath(path))  # as `python FILE` puts it
    runpy.run_path(path, run_name="__main__")
else:
    sys.argv[0] = "python -m unittest"
    sys.path[0] = ""  # as `python -m unittest` puts it: the current directory
    unittest.main(module=None)
