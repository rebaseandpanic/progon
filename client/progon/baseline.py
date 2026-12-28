"""Baseline comparison: does the selection fail without the patch?

After the main selection, the runner reverts the given patch in the snapshot
(`git apply -R`) and runs the same selection again with the same fixtures.
The expectation for a regression test is green with the patch and red without
it. Tests that fail without the patch and pass with it are the FAIL_TO_PASS
set: the evidence that the tests catch the bug.
"""

from . import model


def compare(adapter, results, plan, runner_stages, tests_with):
    info = runner_stages.get("baseline")
    if not info:
        return {"holds": False, "line": "baseline: not run (the main selection did not finish)"}
    if info["status"] == "skipped" and info["exit"] == "diagnostic_budget":
        return {"holds": False, "skip_reason": "diagnostic_budget",
                "line": "baseline: not run (the baseline diagnostic used the remaining run budget)"}
    if info["status"] == "fail":
        return {"holds": False, "line": "baseline: the patch could not be reverted; see the baseline stage log"}
    report_dir = results / (adapter.name + "-baseline")
    tests_without, _, _ = adapter.collect(report_dir, plan["options"], plan["selection"])
    _, with_totals = model.totals(tests_with)
    _, without_totals = model.totals(tests_without)
    passed_with = {_key(t) for t in tests_with if model.is_counted(t) and t["status"] == model.PASSED}
    failed_without = {_key(t) for t in tests_without if model.is_counted(t) and t["status"] == model.FAILED}
    shown_as = {_key(t): _shown(t) for t in list(tests_without) + list(tests_with)}
    fail_to_pass = sorted(passed_with & failed_without, key=lambda k: shown_as[k])
    unsure = sorted({_shown(t) for t in list(tests_with) + list(tests_without)
                     if model.is_counted(t) and (t.get("extra") or {}).get("unsure")})
    totals = {"passed": without_totals["passed"], "failed": without_totals["failed"],
              "skipped": without_totals["skipped"]}
    if unsure:
        # a test named by where its line stands may be another test's: no match of the two runs is sure
        shown = ", ".join(unsure[:3]) + (" and %d more" % (len(unsure) - 3) if len(unsure) > 3 else "")
        return {"holds": False, "undecided": True,
                "line": "baseline: CANNOT TELL — the text of unittest names %d test(s) only by where their lines "
                        "stand (%s): progon's runner recorded no outcomes for them" % (len(unsure), shown),
                "fail_to_pass": [], "without": totals, "tests_without": tests_without}
    green_with = with_totals["failed"] == 0 and with_totals["passed"] > 0
    red_without = without_totals["failed"] > 0
    # it holds when tests that pass with the patch fail without it: a failure without it that no test of the main run
    # answers for (named another way, or a test the main run did not have) shows the two runs apart, not a hold
    holds = green_with and red_without and bool(fail_to_pass)
    if holds:
        line = "baseline: holds — green with the patch, red without it (%d test(s) fail without it)" % len(fail_to_pass)
    else:
        parts = []
        if not green_with:
            parts.append("not green with the patch")
        if not red_without:
            parts.append("still green without the patch (%d passed)" % without_totals["passed"])
        elif not fail_to_pass:
            unmatched = sorted(shown_as[k] for k in failed_without - passed_with)
            shown = ", ".join(unmatched[:3])
            if len(unmatched) > 3:
                shown += " and %d more (all in tests_without)" % (len(unmatched) - 3)
            parts.append("red without the patch, but no test that passed with it failed without it (%d failed "
                         "without it: %s)" % (without_totals["failed"], shown))
        line = "baseline: DOES NOT HOLD — " + ", ".join(parts)
    return {"holds": holds, "line": line, "fail_to_pass": [shown_as[k] for k in fail_to_pass],
            "without": totals, "tests_without": tests_without}


def _shown(test):
    # `suite name` as a reader knows it: a subtest by its test's short name
    return "%s %s" % (model.suite_key(test), (test.get("extra") or {}).get("subtestOf") or test["name"])


def _key(test):
    # A subtest that fails stands for its test: the run that passes reports the test itself. A test whose full id is
    # known (`extra.key`: unittest's) is matched by it, its short name only shown
    extra = test.get("extra") or {}
    return (model.suite_key(test), extra.get("key") or extra.get("subtestOf") or test["name"])
