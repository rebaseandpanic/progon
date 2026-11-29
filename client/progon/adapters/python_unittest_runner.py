"""progon's unittest runner: unittest as `python -m unittest` runs it (`discover ...` or test names), or a test file as
`python FILE` runs it (`--file FILE ...`), with the same output, and with a result that also writes each failure's
exception, as unittest holds it before formatting it, to $PROGON_UNITTEST_FACTS (JSON lines): the test as unittest
names it in its report, the exception's own lines (`traceback.format_exception_only`; an exception group's members
below its line) and the frames of its traceback that unittest shows (not its own). A file whose tests run with a
runner of their own writes no facts.
"""
import json
import os
import runpy
import sys
import traceback
import unittest

FACTS = os.environ.get("PROGON_UNITTEST_FACTS")
FILE = os.environ.get("PROGON_UNITTEST_FILE", "")


class FactsResult(unittest.TextTestResult):
    def _fact(self, test, err):
        if not FACTS or err is None:
            return
        kind, value, tb = err
        frames = []
        while tb is not None:
            if "__unittest" not in tb.tb_frame.f_globals:  # unittest's own frames, which it leaves out too
                frames.append([tb.tb_frame.f_code.co_filename, tb.tb_lineno])
            tb = tb.tb_next
        message = "".join(traceback.format_exception_only(kind, value)).rstrip("\n")
        for member in getattr(value, "exceptions", None) or []:  # an exception group: its members below its line
            if isinstance(member, BaseException):
                message += "\n" + "".join("  " + line for line in traceback.format_exception_only(type(member), member))
                message = message.rstrip("\n")
        with open(FACTS, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"file": FILE, "test": self.getDescription(test), "message": message,
                                     "frames": frames}) + "\n")

    def addFailure(self, test, err):
        self._fact(test, err)
        super().addFailure(test, err)

    def addError(self, test, err):
        self._fact(test, err)
        super().addError(test, err)

    def addSubTest(self, test, subtest, err):
        if err is not None:
            self._fact(subtest, err)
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
