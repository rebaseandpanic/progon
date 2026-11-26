"""What a kind says about the tests it collected: tests to leave out, and skips that count as failures.

`ignore_tests` drops tests from the results: a test whose name or `suite/name` matches a glob is not run
for the verdict (a precondition marker that always passes would otherwise make a run with no real test look
green). `skipped = "fail"` turns every skipped test into a failure with its skip reason, except those that
match `skipped_allow`: a layer that skips when its environment is missing then fails instead of passing quietly.
"""

import fnmatch

from . import model

IGNORED_KEY = "ignored_tests"


def _matches(test, patterns):
    key = model.suite_key(test) + "/" + test["name"]
    return any(fnmatch.fnmatchcase(test["name"], p) or fnmatch.fnmatchcase(key, p) for p in patterns)


def apply(tests, policy):
    """(tests, ignored count). `policy`: {"ignore": [...], "skipped": "warn"|"fail", "skipped_allow": [...]}."""
    ignore = policy.get("ignore") or []
    kept = [t for t in tests if not (ignore and _matches(t, ignore))]
    ignored = len(tests) - len(kept)
    if policy.get("skipped") == "fail":
        allow = policy.get("skipped_allow") or []
        for index, test in enumerate(kept):
            if test["status"] == model.SKIPPED and model.is_counted(test) and not (allow and _matches(test, allow)):
                reason = (test.get("message") or "").strip().splitlines()
                message = "skipped (skipped = \"fail\")" + (": " + reason[0] if reason else "")
                failed = dict(test, status=model.FAILED, message=message, rawStatus="skipped")
                kept[index] = failed
    return kept, ignored
