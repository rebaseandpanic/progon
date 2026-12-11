"""progon's unittest runner: unittest as `python -m unittest` runs it (`discover ...` or test names), or a test file as
`python FILE` runs it (`--file FILE ...`), with the same run and output, and with a result that also writes the
outcome of each test and of each subtest that does not pass to $PROGON_UNITTEST_FACTS (JSON lines):

- {"kind": "start", "proc", "file"} when the process starts (`proc` tells the processes apart: a file may run twice)
- {"kind": "outcome", "proc", "run", "file", "id", "parent", "desc", "outcome": pass | fail | error | skip | xfail |
  xpass, "reason": a skip's reason, "text": the error as unittest formatted it, "frames", "last": the last frame as
  the text prints it, "exc": the exception's type as the text names it}
- {"kind": "done", "proc", "run", "file", "records": the outcome records the run wrote, "testsRun"} when a run ends.

The runner calls no code of the tests that unittest would not call: a test's id is made from its class and method
name, as TestCase.id() makes it (a class's own id() or __str__ is never called); a subtest's description and a
fixture's are the ones unittest itself asked for (getDescription) or holds (_ErrorHolder.description); an error's
text is the one unittest formatted for its report, its frames are read from the traceback's attributes. A test
whose identity cannot be had so (no TestCase, a description unittest did not ask for) stops the records of its run,
which then has no "done": the adapter reads that run's text. So does any record that cannot be made or written.
A file whose tests run with a runner of their own writes none for those.

It runs on every Python the unittest modes take, 2.7 and 3.6 included: nothing in it is newer than they are (no
f-string, no keyword-only argument, no annotation, no `super()` without arguments, no `time_ns`). Should it still not
install its result on a Python (anything at all going wrong while it does), unittest runs as it would without it and
writes no records: the adapter reads the run's text.
"""
import io
import json
import os
import runpy
import sys
import time
import unittest
import unittest.case
import unittest.suite

FACTS = os.environ.get("PROGON_UNITTEST_FACTS")
FILE = os.environ.get("PROGON_UNITTEST_FILE", "")
PROC = "%d.%d" % (os.getpid(), int(time.time() * 1000000))
TEXT = (str, type(u""))  # a text on Python 2 may be either
TEXT_MAX = 20000  # the error's text kept in a record; the report's own text has all of it
# unittest's own classes for a subtest and a class or module fixture's error (a Python without them: no subtest or
# fixture is recorded, its run's text is read)
SUBTEST = getattr(unittest.case, "_SubTest", None)
HOLDER = getattr(unittest.suite, "_ErrorHolder", None)


def _file():
    return os.path.normpath(FILE) if FILE else ""


def _write(record):
    data = json.dumps(record) + "\n"
    if not isinstance(data, type(u"")):
        data = data.decode("ascii")  # Python 2's json.dumps gives ASCII bytes
    with io.open(FACTS, "a", encoding="utf-8") as handle:
        handle.write(data)


def _frames(err):
    """(frames, last, exc) from attributes only: the frames with absolute paths (a relative file name is relative to
    the directory the tests run in), without unittest's own, as its report leaves them out; the last frame as the
    report prints it; the exception's type as the report names it."""
    frames, last = [], None
    tb = err[2] if err else None
    while tb is not None:
        if "__unittest" not in tb.tb_frame.f_globals:
            name = tb.tb_frame.f_code.co_filename
            frames.append([os.path.abspath(name), tb.tb_lineno])
            last = [name, tb.tb_lineno]
        tb = tb.tb_next
    exc = None
    if err and isinstance(err[0], type):
        # the name as traceback prints it; Python 2 has no __qualname__ and keeps the built-in ones in `exceptions`
        module = err[0].__dict__.get("__module__")
        qualname = err[0].__dict__.get("__qualname__") or err[0].__dict__.get("__name__") or err[0].__name__
        if isinstance(qualname, TEXT):
            exc = qualname if module in ("builtins", "exceptions", "__main__", None) else "%s.%s" % (module, qualname)
    return frames, last, exc


def _is_subtest(test):
    return SUBTEST is not None and isinstance(test, SUBTEST)


def _plain_id(test):
    """TestCase.id() as unittest's own TestCase makes it, from the class and the method name; None for another."""
    if HOLDER is not None and type(test) is HOLDER:
        return test.description  # unittest's own: "setUpClass (pkg.mod.Class)"
    if isinstance(test, unittest.TestCase) and not _is_subtest(test):
        method = test.__dict__.get("_testMethodName")
        if isinstance(method, TEXT):
            cls = type(test)
            return "%s.%s.%s" % (cls.__module__, getattr(cls, "__qualname__", cls.__name__), method)
    return None


class FactsResult(unittest.TextTestResult):
    _runs = 0

    def startTestRun(self):
        FactsResult._runs += 1
        self._run = FactsResult._runs
        self._written = 0
        self._broken = not FACTS
        self._described = {}  # id(test object) -> (it, the description unittest asked for), for the test running
        unittest.TextTestResult.startTestRun(self)

    def stopTest(self, test):
        unittest.TextTestResult.stopTest(self, test)
        # the descriptions are of the test that ran and its subtests: no test object is kept past its test
        self.__dict__.get("_described", {}).clear()

    def getDescription(self, test):
        description = unittest.TextTestResult.getDescription(self, test)
        try:
            self.__dict__.setdefault("_described", {}).setdefault(id(test), (test, description))
        except Exception:
            self._broken = True
        return description

    def _record(self, test, outcome, err=None, reason=None, parent=None, text=None):
        # after unittest's own handling; never in the way of the tests: whatever goes wrong stops the records of
        # this run, and the adapter reads its text instead
        if getattr(self, "_broken", True):
            return
        try:
            if _is_subtest(test):
                parent = parent if parent is not None else test.test_case
                base = _plain_id(parent)
                known = self._described.get(id(test))
                mine = self._described.get(id(parent))
                if base is None or known is None or mine is None or known[0] is not test or mine[0] is not parent:
                    self._broken = True  # a subtest unittest did not describe: no identity of its own
                    return
                head, sub = mine[1].split("\n", 1)[0], known[1]
                doc = mine[1].split("\n", 1)[1] if "\n" in mine[1] else ""
                if doc and sub.endswith("\n" + doc):
                    sub = sub[:-len(doc) - 1]
                if not sub.startswith(head + " "):
                    self._broken = True
                    return
                own, parent_id = base + sub[len(head):], base
            else:
                own, parent_id = _plain_id(test), None
                if own is None:
                    self._broken = True
                    return
            frames, last, exc = _frames(err)
            record = {"kind": "outcome", "proc": PROC, "run": self._run, "file": _file(), "id": own,
                      "parent": parent_id, "outcome": outcome, "reason": reason if isinstance(reason, TEXT) else None,
                      "text": (text or "")[-TEXT_MAX:] or None, "frames": frames, "last": last, "exc": exc}
            _write(record)
            self._written += 1
        except Exception:
            self._broken = True

    @staticmethod
    def _last_text(entries, test):
        # the text unittest formatted for this test's report, the last entry of its list
        return entries[-1][1] if entries and entries[-1][0] is test else None

    def stopTestRun(self):
        unittest.TextTestResult.stopTestRun(self)
        if getattr(self, "_broken", True):
            return
        try:
            _write({"kind": "done", "proc": PROC, "run": self._run, "file": _file(), "records": self._written,
                    "testsRun": self.testsRun})
        except Exception:
            self._broken = True

    def addSuccess(self, test):
        unittest.TextTestResult.addSuccess(self, test)
        self._record(test, "pass")

    def addFailure(self, test, err):
        unittest.TextTestResult.addFailure(self, test, err)
        self._record(test, "fail", err, text=self._last_text(self.failures, test))

    def addError(self, test, err):
        unittest.TextTestResult.addError(self, test, err)
        self._record(test, "error", err, text=self._last_text(self.errors, test))

    def addSkip(self, test, reason):
        unittest.TextTestResult.addSkip(self, test, reason)
        self._record(test, "skip", reason=reason)

    def addExpectedFailure(self, test, err):
        unittest.TextTestResult.addExpectedFailure(self, test, err)
        self._record(test, "xfail", err, text=self._last_text(self.expectedFailures, test))

    def addUnexpectedSuccess(self, test):
        unittest.TextTestResult.addUnexpectedSuccess(self, test)
        self._record(test, "xpass")

    def addSubTest(self, test, subtest, err):
        unittest.TextTestResult.addSubTest(self, test, subtest, err)
        if err is not None:  # a subtest that passes has no result of its own: its test's stands for it
            failed = issubclass(err[0], test.failureException)
            entries = self.failures if failed else self.errors
            self._record(subtest, "fail" if failed else "error", err, parent=test,
                         text=self._last_text(entries, subtest))


def main():
    global FACTS
    if FACTS:
        try:
            _write({"kind": "start", "proc": PROC, "file": _file()})
        except Exception:
            FACTS = None
    try:
        unittest.TextTestRunner.resultclass = FactsResult
    except Exception:  # unittest as it is, without records
        FACTS = None
    if len(sys.argv) > 2 and sys.argv[1] == "--file":
        path = sys.argv[2]
        sys.argv = [path] + sys.argv[3:]
        sys.path[0] = os.path.dirname(os.path.abspath(path))  # as `python FILE` puts it
        # Python runs a script by its absolute path (its __file__ and its tracebacks' file name); argv[0] stays as
        # given
        runpy.run_path(os.path.abspath(path), run_name="__main__")
    else:
        sys.argv[0] = "python -m unittest"
        sys.path[0] = ""  # as `python -m unittest` puts it: the current directory
        unittest.main(module=None)


# Only when run as the program: a child that multiprocessing starts with "spawn" (or "forkserver") imports the main
# module again by its path as __mp_main__, and must find nothing to run here, as with `python -m unittest`
if __name__ == "__main__":
    main()
