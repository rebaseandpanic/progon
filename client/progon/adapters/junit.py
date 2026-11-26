"""JUnit XML → normalized tests. Shared by the adapters whose tools write JUnit.

Handles `<testsuites>` with nested `<testsuite>` elements and a bare
`<testsuite>` root. A `<testcase>` with `<failure>` or `<error>` failed, with
`<skipped>` was skipped, otherwise passed. The suite of a test is the name of
its innermost `<testsuite>` unless the adapter asks for the `classname`.
"""

import xml.etree.ElementTree as ET
from pathlib import Path

from .. import model

OUTPUT_TAIL_LINES = 50
REPO_PREFIX = "/work/repo/"


def _tag(element):
    return element.tag.rsplit("}", 1)[-1]


def parse_file(path, suite_from="testsuite", location_from=None):
    """Parse one JUnit file. `location_from(test_text)` may return (file, line) for a failure."""
    tree = ET.parse(path)
    root = tree.getroot()
    tests = []

    def walk(element, suite_name):
        for child in element:
            tag = _tag(child)
            if tag == "testsuite":
                walk(child, child.get("name") or suite_name)
            elif tag == "testcase":
                tests.append(_case(child, suite_name, suite_from, location_from))

    if _tag(root) == "testsuite":
        walk(root, root.get("name") or Path(path).stem)
    else:
        walk(root, Path(path).stem)
    return tests


def _case(case, suite_name, suite_from, location_from):
    name = case.get("name") or "(unnamed)"
    classname = case.get("classname") or ""
    suite = classname if suite_from == "classname" and classname else suite_name
    try:
        duration_ms = round(float(case.get("time") or 0) * 1000)
    except ValueError:
        duration_ms = 0
    status = model.PASSED
    raw = "passed"
    message = None
    trace = None
    for child in case:
        tag = _tag(child)
        if tag in ("failure", "error"):
            status = model.FAILED
            raw = tag
            message = child.get("message") or None
            body = (child.text or "").strip()
            trace = body or None
            if not message and body:
                message = body.splitlines()[0]
            break
        if tag == "skipped":
            status = model.SKIPPED
            raw = "skipped"
            # pytest puts `path:line: reason` in the body and the bare reason in `message`.
            body = (child.text or "").strip()
            message = _repo_relative(body.splitlines()[0]) if body else child.get("message") or None
    output = []
    for child in case:
        if _tag(child) in ("system-out", "system-err") and child.text:
            output += [l for l in child.text.splitlines() if l.strip()]
    file_path = case.get("file")
    line = None
    if case.get("line"):
        try:
            line = int(case.get("line"))
        except ValueError:
            line = None
    if status == model.FAILED and location_from is not None and not line:
        found = location_from("%s\n%s" % (message or "", trace or ""))
        if found:
            file_path, line = found
    extra = {}
    if classname:
        extra["classname"] = classname
    if output:
        extra["output"] = "\n".join(output[-OUTPUT_TAIL_LINES:])
    return model.new_test(name, status, [suite], duration_ms, message=message, trace=trace, filePath=file_path,
                          line=line, rawStatus=raw, extra=extra)


def _repo_relative(text):
    return text[len(REPO_PREFIX):] if text.startswith(REPO_PREFIX) else text


def parse_dir(directory, pattern="*.xml", **kwargs):
    tests = []
    for path in sorted(Path(directory).glob(pattern)):
        try:
            tests += parse_file(path, **kwargs)
        except ET.ParseError as exc:
            raise ValueError("%s: invalid JUnit XML: %s" % (path, exc)) from None
    return tests
