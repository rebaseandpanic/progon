"""progon's unittest runner: unittest as `python -m unittest` runs it (`discover ...` or test names), or a test file as
`python FILE` runs it (`--file FILE ...`), with the same output, and with a result that also writes the outcome of
each test and of each subtest that does not pass to $PROGON_UNITTEST_FACTS (JSON lines), as unittest holds it:

- {"kind": "outcome", "run", "file", "id": test.id(), "parent": the test's id for a subtest, else null,
  "desc": str(test), "outcome": pass | fail | error | skip | xfail | xpass, "reason": a skip's reason,
  "message": the exception's own lines (`traceback.format_exception_only`; an exception group's members below its
  line), "frames": the frames of its traceback unittest shows (not its own), each with its absolute path}
- {"kind": "done", "run", "file", "records": the outcome records the run wrote, "testsRun"} when a run ends.

`run` tells the runs of one process apart (a file may run unittest more than once). The outcomes of a run are complete
only with its "done" and as many records as it says. Recording never changes the run: once a record cannot be made
or written the run writes no more, so it has no "done", and the adapter reads that run's text. A file whose tests run
with a runner of their own writes none.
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


def _exception(err):
    """(message, frames) of an exception as unittest holds it."""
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
    return message, frames


class FactsResult(unittest.TextTestResult):
    _runs = 0

    def startTestRun(self):
        FactsResult._runs += 1
        self._run = "%d.%d" % (os.getpid(), FactsResult._runs)
        self._written = 0
        self._broken = not FACTS
        super().startTestRun()

    def _record(self, test, outcome, err=None, reason=None):
        # never in the way of the tests: whatever goes wrong here stops the records of this run, and the adapter
        # reads its text instead
        if getattr(self, "_broken", True):
            return
        try:
            parent = getattr(test, "test_case", None)  # a subtest
            record = {"kind": "outcome", "run": self._run, "file": os.path.normpath(FILE) if FILE else "",
                      "id": test.id(), "parent": parent.id() if parent is not None else None, "desc": str(test),
                      "outcome": outcome, "reason": None if reason is None else str(reason),
                      "message": None, "frames": []}
            if err is not None:
                record["message"], record["frames"] = _exception(err)
            self._write(record)
            self._written += 1
        except Exception:
            self._broken = True

    def _write(self, record):
        line = json.dumps(record)
        with open(FACTS, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def stopTestRun(self):
        super().stopTestRun()
        if getattr(self, "_broken", True):
            return
        try:
            self._write({"kind": "done", "run": self._run, "file": os.path.normpath(FILE) if FILE else "",
                         "records": self._written, "testsRun": self.testsRun})
        except Exception:
            self._broken = True

    def addSuccess(self, test):
        self._record(test, "pass")
        super().addSuccess(test)

    def addFailure(self, test, err):
        self._record(test, "fail", err)
        super().addFailure(test, err)

    def addError(self, test, err):
        self._record(test, "error", err)
        super().addError(test, err)

    def addSkip(self, test, reason):
        self._record(test, "skip", reason=reason)
        super().addSkip(test, reason)

    def addExpectedFailure(self, test, err):
        self._record(test, "xfail")
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test):
        self._record(test, "xpass")
        super().addUnexpectedSuccess(test)

    def addSubTest(self, test, subtest, err):
        if err is not None:  # a subtest that passes has no result of its own: its test's stands for it
            self._record(subtest, "fail" if issubclass(err[0], test.failureException) else "error", err)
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
