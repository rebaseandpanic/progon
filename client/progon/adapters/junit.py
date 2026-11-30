"""JUnit XML → normalized tests: the layer shared by the adapters whose tools write JUnit (docs/adapters.md).

Reading (`parse_file`, `parse_dir`, `parse_copied`). `<testsuites>` with nested `<testsuite>` elements and a bare
`<testsuite>` root; a `<testcase>` outside any suite belongs to `default_suite` (the file's stem). The suite of a test
is the name of its innermost `<testsuite>` unless the adapter asks for the `classname`. A `<testcase>` with
`<failure>` or `<error>` failed; with `<skipped>`, or with a `status` of `disabled`, `notrun`, `skipped` or `ignored`
(CTest), was skipped; one whose `<skipped>` has `type="todo"` (the Node test runner) passed, as a TAP TODO does,
even when it also holds a failure; otherwise it passed. Retries: `<flakyFailure>`/`<flakyError>` in a passed case and
`<rerunFailure>`/`<rerunError>` in a failed one (Surefire, nextest) set `extra.attempts`, and a passed case with
earlier failed attempts gets `extra.flaky`. Every `<testcase>` is a result of its own: cases are never merged, so
the reruns Surefire writes as separate cases (with `@Nested` classes) count as separate tests, a failed first attempt
included; a false red is safer than a pass hiding an independent failure.

Failure detail. `message` is the failure's `message` attribute, unless it is only a header (Rust's `thread '...'
panicked at ...`) or missing: then it is the first paragraph of the body, without the line that names the test
(PHPUnit) or the panic header. The location: what `locate(Failure)` finds; else the case's `file`/`line` attributes;
else what `location_from(text)` finds; paths under /work/repo/ are made relative to it.
`locate_path_line` and `java_frame` are hooks for the common cases.

Collecting. `clear_fragment` and `copy_fragment` are the runner lines that remove reports left in the snapshot before
the tool runs and copy the files the tool wrote (globs relative to the working directory) into the report directory
as `junit/<n>.xml` with `junit.tsv` mapping n to the path; `parse_copied` reads them back.

Live progress (`progress_program`): an awk filter built from `ProgressRule`s, one per kind of console line the tool
prints per test, which keeps counts.tsv and failures.tsv; the JUnit files themselves are written at the end.
"""

import re
import shlex
import xml.etree.ElementTree as ET
from collections import namedtuple
from pathlib import Path

from .. import model

OUTPUT_TAIL_LINES = 50
MESSAGE_LINES = 10
REPO_PREFIX = "/work/repo/"
JUNIT_DIR = "junit"
JUNIT_TABLE = "junit.tsv"
JUNIT_FAILED = "junit-failed.txt"  # the matching files that could not be copied
JUNIT_STALE = "junit-stale.txt"  # reports of the snapshot the clear could not remove: nothing is copied then
# What a stop copied (Adapter.stop_fragment): a directory of its own, so that a copy the stop's bound cuts short never
# takes away what the end of the tests had already put into the results; STOP_DONE when it copied to its end.
STOP_DIR = "stopped"
STOP_DONE = "done"
STOPPED = "stopped"  # rawStatus of what a stop ended: a report it cut off, a script it ended

SKIPPED_STATUSES = ("disabled", "notrun", "skipped", "ignored")
PANIC_HEADER_RE = re.compile(r"^thread '.*'(?: \(\d+\))? panicked at ")  # Rust 1.89+ adds the thread's id
RUST_NOTE_RE = re.compile(r"^note: run with `RUST_BACKTRACE=")
# `path/to/file.ext:LINE` (optionally `:COLUMN`), relative or under /work/repo/: never a path outside the snapshot.
PATH_LINE_RE = re.compile(r"(?<![\w/.-])((?:/work/repo/)?(?![/.])[\w./-]*\w\.[A-Za-z]\w*):(\d+)(?::\d+)?")

# What a location hook receives about a failed test case.
Failure = namedtuple("Failure", "name classname file text output")
COPIED_NUMBER_RE = re.compile(r"^[1-9][0-9]*$")


def _tag(element):
    return element.tag.rsplit("}", 1)[-1]


def parse_file(path, suite_from="testsuite", location_from=None, locate=None, default_suite=None):
    """Parse one JUnit file into test records.

    `locate(Failure)` or `location_from(text)` may return (file, line) for a failure; `default_suite` names the suite
    of test cases outside any `<testsuite>` (default: the file's stem).
    """
    tree = ET.parse(path)
    root = tree.getroot()
    tests = []
    hooks = (location_from, locate)

    def walk(element, suite_name):
        for child in element:
            tag = _tag(child)
            if tag == "testsuite":
                walk(child, child.get("name") or suite_name)
            elif tag == "testcase":
                tests.append(_case(child, suite_name, suite_from, hooks))

    outer = default_suite or Path(path).stem
    if _tag(root) == "testsuite":
        walk(root, root.get("name") or outer)
    else:
        walk(root, outer)
    return tests


def _case(case, suite_name, suite_from, hooks):
    name = case.get("name") or "(unnamed)"
    classname = case.get("classname") or ""
    suite = classname if suite_from == "classname" and classname else suite_name
    if suite_from == "file" and case.get("file"):  # the Node test runner names each case's file
        suite = _repo_relative(case.get("file"))
    duration_ms = _milliseconds(case.get("time"))
    status = model.PASSED
    raw = "passed"
    message = None
    trace = None
    todo = None
    flaky = reruns = 0
    retried = None  # the output of the first failed try: a test failed by policy after a passing retry has none of its own
    for child in case:
        tag = _tag(child)
        if tag in ("failure", "error") and status != model.FAILED:
            status = model.FAILED
            raw = tag
            body = (child.text or "").strip()
            trace = body or None
            message = _failure_message(child.get("message"), body, name, case.get("class") or classname) \
                or child.get("type") or None  # nextest's `<failure type="test timeout"/>`
        elif tag == "skipped" and child.get("type") == "todo":
            todo = child.get("message") or None
        elif tag == "skipped" and status == model.PASSED:
            status = model.SKIPPED
            raw = "skipped"
            # pytest puts `path:line: reason` in the body and the bare reason in `message`.
            body = (child.text or "").strip()
            message = _repo_relative(body.splitlines()[0]) if body else child.get("message") or None
        elif tag in ("flakyFailure", "flakyError"):
            flaky += 1
            retried = retried or (child.text or "").strip() or None
        elif tag in ("rerunFailure", "rerunError"):
            reruns += 1
            retried = retried or (child.text or "").strip() or None
    if status == model.PASSED and (case.get("status") or "").lower() in SKIPPED_STATUSES:
        status = model.SKIPPED
        raw = case.get("status").lower()
        message = raw
    if any(_tag(c) == "skipped" and c.get("type") == "todo" for c in case):
        # The Node test runner's todo: reported, never counted as a failure.
        status, raw, message, trace = model.PASSED, "todo", todo, None
    output = []
    for child in case:
        if _tag(child) in ("system-out", "system-err") and child.text:
            output += [l for l in child.text.splitlines() if l.strip()]
    file_path = _repo_relative(case.get("file")) if case.get("file") else None
    line = _integer(case.get("line"))
    if status == model.FAILED and trace is None and retried:
        trace = retried
    if status == model.FAILED:
        found = _locate(hooks, Failure(name, classname, file_path, "%s\n%s" % (message or "", trace or ""),
                                       "\n".join(output)), line is not None)
        if found:
            file_path, line = found
    extra = {}
    if classname:
        extra["classname"] = classname
    if output:
        extra["output"] = "\n".join(output[-OUTPUT_TAIL_LINES:])
    if status == model.PASSED and flaky:
        extra["flaky"] = True
        extra["attempts"] = flaky + 1
        raw = "flaky"
    elif status == model.FAILED and (reruns or flaky):
        # failed every try (`rerunFailure`), or passed a retry that the tool's policy still fails (nextest's
        # flaky-result = "fail": `failure` with `flakyFailure`)
        extra["attempts"] = reruns + flaky + 1
        if flaky:
            extra["flaky"] = True
    return model.new_test(name, status, [suite], duration_ms, message=message, trace=trace, filePath=file_path,
                          line=line, rawStatus=raw, extra=extra)


def _milliseconds(value):
    text = (value or "").strip()
    if "," in text:
        # Locale-formatted times: `1,234.5` (grouping) or `0,25` (decimal comma).
        text = text.replace(",", "") if "." in text else text.replace(",", ".")
    try:
        return round(float(text or 0) * 1000)
    except ValueError:
        return 0


def _integer(value):
    try:
        return int(value) if value else None
    except ValueError:
        return None


def _failure_message(attribute, body, name, classname):
    """The assertion lines of a failure: its message attribute, or the first paragraph of the body."""
    if attribute and not PANIC_HEADER_RE.match(attribute):
        return attribute
    lines = body.splitlines()
    while lines and (not lines[0].strip() or _names_test(lines[0].strip(), name, classname)
                     or PANIC_HEADER_RE.match(lines[0])):
        lines.pop(0)
    paragraph = []
    for line in lines:
        if not line.strip() or RUST_NOTE_RE.match(line):
            break
        paragraph.append(line.rstrip())
    return "\n".join(paragraph[:MESSAGE_LINES]) or attribute or None


def _names_test(line, name, classname):
    """Whether a body line is the test's own id, as PHPUnit writes `Class::method` before the assertion."""
    if line == name:
        return True
    qualified = classname.replace(".", "\\")
    return line in ("%s::%s" % (classname, name), "%s::%s" % (qualified, name), "%s.%s" % (classname, name))


def _locate(hooks, failure, has_line):
    """`locate` overrides the case's own line; `location_from` is asked only for a case without one."""
    location_from, locate = hooks
    found = locate(failure) if locate is not None else None
    if not found and location_from is not None and not has_line:
        found = location_from(failure.text)
    return found


def _repo_relative(text):
    return text[len(REPO_PREFIX):] if text.startswith(REPO_PREFIX) else text


def locate_path_line(failure):
    """A `locate` hook: the first `file.ext:LINE` inside the snapshot in the failure (PHPUnit, Rust panics, Node),
    else in the test's output (CTest writes only a verdict word as the failure)."""
    for text in (failure.text, failure.output or ""):
        for match in PATH_LINE_RE.finditer(text):
            return _repo_relative(match.group(1)), int(match.group(2))
    return None


def java_frame(roots=(), base=None):
    """A `locate` hook for JVM stacks: the frame of the test's own class, `at pkg.Class.method(File.java:N)` (also
    with a class loader or module before the class, as Gradle writes `at app//pkg.Class...`).

    The frame of the exact class (a nested `Outer$Inner` included) is taken first, else one of its outermost class or
    a class nested in it. The file is the package path of the class plus the frame's file name, under the first of
    `roots` (source roots relative to `base`, the local tree of the sources, e.g. "src/test/java") where that file
    exists; without `base`, or when no root holds it, the package path alone.
    """
    def frames(classname):
        # Java 9+ may prefix the class with its class loader and module: `app//pkg.Class`, `java.base/java.x.Y`.
        # the method may hold spaces and parentheses (a Spock feature method is named by its sentence): the file and line
        # are the frame's last group
        return re.compile(r"^\s*at (?:[^\s/()]*/){0,2}%s\.[^\n]+?\(([\w$-]+\.(?:java|kt|groovy|scala)):(\d+)\)[ \t]*$"
                          % classname, re.MULTILINE)

    def locate(failure):
        if not failure.classname:
            return None
        outer = failure.classname.split("$", 1)[0]
        match = (frames(re.escape(failure.classname)).search(failure.text)
                 or frames(re.escape(outer) + r"(?:\$[\w$]+)?").search(failure.text))
        if not match:
            return None
        package = outer.rsplit(".", 1)[0].replace(".", "/") if "." in outer else ""
        relative = (package + "/" if package else "") + match.group(1)
        if base is not None:
            for root in roots:
                if (Path(base) / root / relative).is_file():
                    return "%s/%s" % (root.rstrip("/"), relative), int(match.group(2))
        return relative, int(match.group(2))
    return locate


def parse_files(paths, **kwargs):
    """Parse the JUnit files of one run, every case a test of its own. An invalid file raises ValueError naming it."""
    return _parse_all([(path, path) for path in paths], kwargs)


def _parse_all(files, kwargs):
    kwargs = dict(kwargs)
    cut_off = kwargs.pop("_cut_off", False)
    parsed = []
    for local, shown in files:
        try:
            parsed += parse_file(local, **kwargs)
        except ET.ParseError as exc:
            if not cut_off:
                raise ValueError("%s: invalid JUnit XML: %s" % (shown, exc)) from None
            # copied after a stop: the stop came while the tool wrote it
            parsed.append(model.new_test("(report) %s" % shown, model.FAILED, [shown], filePath=shown,
                                         message="not a whole JUnit report: the run was stopped while it was written "
                                                 "(%s)" % exc, rawStatus=STOPPED))
    return parsed


def copied_dir(report_dir):
    """(the directory whose `junit/` and `junit.tsv` hold the run's reports, whether a stop copied them): the stop's
    copy when it copied to its end, or when the end of the tests copied nothing (what the stop copied before its bound
    is all there is); else what the end of the tests copied."""
    report_dir = Path(report_dir)
    stopped = report_dir / STOP_DIR
    if (stopped / STOP_DONE).is_file() or (not (report_dir / JUNIT_TABLE).is_file()
                                           and (stopped / JUNIT_TABLE).is_file()):
        return stopped, True
    return report_dir, False


def parse_dir(directory, pattern="*.xml", **kwargs):
    """The files of `directory` matching `pattern`, in name order, read as by `parse_files`."""
    return parse_files(sorted(Path(directory).glob(pattern)), **kwargs)


# --- Collecting the files a tool wrote ------------------------------------------------------------------------------

def clear_fragment(globs, report="$R"):
    """A runner line that removes the files matching `globs` (relative to the working directory) before the tool runs:
    reports left in the snapshot are not this run's. One it cannot remove (a directory the run may not write) is listed
    in `<report>/junit-stale.txt`: then no report is copied (`copy_fragment`) and `parse_copied` says why, rather than
    take it for the run's. `globs` are paths or globs without spaces, quotes or `..`."""
    return ("for j in %s; do if [ -f \"$j\" ] || [ -L \"$j\" ]; then rm -f \"$j\"; fi;"
            " if [ -f \"$j\" ] || [ -L \"$j\" ]; then printf '%%s\\n' \"$j\" >> \"%s/%s\"; fi; done"
            % (" ".join(globs), report, JUNIT_STALE))


def copy_fragment(globs, report="$R", stale=None):
    """Runner lines that copy every regular file matching `globs` into `<report>/junit/<n>.xml` (never a link), list
    them in `<report>/junit.tsv` (n, path) and print how many there were; a file that cannot be copied is listed in
    `<report>/junit-failed.txt`, which makes `parse_copied` fail. Nothing is copied when the clear left a report of the
    snapshot (`<stale>/junit-stale.txt`, `stale` defaulting to `report`)."""
    stale = "%s/%s" % (stale or report, JUNIT_STALE)
    return [
        'mkdir -p "%s/%s"; : > "%s/%s"; : > "%s/%s"; k=0' % (report, JUNIT_DIR, report, JUNIT_TABLE, report,
                                                           JUNIT_FAILED),
        'if [ -s "%s" ]; then printf %s; else' % (stale, shlex.quote("JUnit files: none copied, the snapshot's "
                                                                     "reports could not all be removed\\n")),
        "for j in %s; do" % " ".join(globs),
        "  if [ -f \"$j\" ] && [ ! -L \"$j\" ]; then",
        "    if cp \"$j\" \"%s/%s/$((k + 1)).xml\"; then k=$((k + 1)); printf '%%s\\t%%s\\n' \"$k\" \"$j\" >> \"%s/%s\";"
        " else printf '%%s\\n' \"$j\" >> \"%s/%s\"; fi" % (report, JUNIT_DIR, report, JUNIT_TABLE, report, JUNIT_FAILED),
        "  fi",
        "done",
        "fi",
        "printf 'JUnit files: %s\\n' \"$k\"",
    ]


def find_clear_fragment(find_args):
    """A runner line that removes the files `find . -type f <find_args>` lists (reports of earlier runs in the
    snapshot)."""
    return "find . -type f %s -exec rm -f {} +" % " ".join(find_args)


def find_copy_fragment(find_args, report="$R", keep=None):
    """As `copy_fragment`, for the files `find . -type f <find_args>` lists: the reports of every module of a build,
    at any depth (POSIX sh has no `**`), those for which the shell condition `keep` (on `$j`) holds when given. A
    `find` that fails (a directory it cannot read) is listed in `junit-failed.txt` with its messages: the reports it
    found may not be all of them."""
    lines = copy_fragment([], report)
    loop = lines.index("for j in ; do")
    listing = '%s/junit-found.txt' % report
    errors = '%s/junit-find.err' % report
    lines[loop:loop + 1] = [
        "if ! find . -type f %s > \"%s.raw\" 2> \"%s\"; then { printf 'find failed:'; tr '\\n' ' ' < \"%s\"; "
        "printf '\\n'; } >> \"%s/%s\"; fi" % (" ".join(find_args), listing, errors, errors, report, JUNIT_FAILED),
        "LC_ALL=C sort \"%s.raw\" > \"%s\" || printf 'cannot sort the reports found\\n' >> \"%s/%s\""
        % (listing, listing, report, JUNIT_FAILED),
        "while IFS= read -r j; do"]
    lines[lines.index("done")] = 'done < "%s"' % listing
    if keep:
        test = '  if [ -f "$j" ] && [ ! -L "$j" ]; then'
        lines[lines.index(test)] = '  if [ -f "$j" ] && [ ! -L "$j" ] && %s; then' % keep
    return lines


def parse_copied(report_dir, kwargs_for=None, by_file=False, **kwargs):
    """(tests, paths) of the files `copy_fragment` copied: the parsed tests (as by `parse_files`) and the workdir paths
    they came from, in order. `kwargs_for(path)`, when given, adds options for the file that came from `path` (a hook
    that depends on the file's module). A row that is not `<n><TAB><path>` with n a positive number naming a regular
    file of `junit/`, a file the runner could not copy, or an invalid file, raises ValueError. With `by_file`, the
    tests come as [(path, tests of that file)] instead.

    A report of the snapshot the clear could not remove (`junit-stale.txt`) raises ValueError naming it: no report of
    the run can be told from it. After a stop (copied_dir), the files are the stop's copy: an invalid file there is
    one the stop cut off while it was written, a failed test `(report) <path>` beside the tests of the others."""
    report_dir = Path(report_dir)
    stale_file = report_dir / JUNIT_STALE
    stale = [l for l in stale_file.read_text(errors="replace").splitlines() if l] if stale_file.is_file() else []
    if stale:
        raise ValueError("report(s) of the snapshot the runner could not remove, so none of the run's is taken: %s"
                         % ", ".join(stale[:5]))
    report_dir, stopped = copied_dir(report_dir)
    if stopped:
        kwargs = dict(kwargs, _cut_off=True)
    failed = report_dir / JUNIT_FAILED
    lost = [l for l in failed.read_text(errors="replace").splitlines() if l] if failed.is_file() else []
    if lost:
        raise ValueError("JUnit file(s) the runner could not copy: %s" % ", ".join(lost[:5]))
    table = report_dir / JUNIT_TABLE
    rows = table.read_text(errors="replace").splitlines() if table.is_file() else []
    files = []
    for row in rows:
        number, _, path = row.partition("\t")
        local = report_dir / JUNIT_DIR / (number + ".xml")
        if not COPIED_NUMBER_RE.match(number) or not path or local.is_symlink() or not local.is_file():
            raise ValueError("%s: not a row of a copied JUnit file: %r" % (table, row))
        files.append((local, path))
    if kwargs_for is None and not by_file:
        return _parse_all(files, kwargs), [path for _, path in files]
    per_file = [(path, _parse_all([(local, path)], dict(kwargs, **(kwargs_for(path) if kwargs_for else {}))))
                for local, path in files]
    if by_file:
        return per_file, [path for _, path in files]
    return [t for _, tests in per_file for t in tests], [path for _, path in files]


# --- Live progress from the console ----------------------------------------------------------------------------------

class ProgressRule:
    """One kind of console line, for `progress_program`.

    `pattern` (a POSIX ERE) selects the line; `kind` is what it reports: `pass`, `fail` or `skip` (a test finished),
    `suite-start` or `suite-end` (a suite begins or ends: a stack of current suites), `total` (the line, `head` and
    `tail` removed, is a number of tests the tool says it will run: added to the total of `total.tsv`), `attempt`
    (a try of a test that failed and may be retried: the test fails only if no later try passes, which a `pass` of the
    same name shows, before a `settle` line or the end of the stream), `settle` (the tries are over: the failed tries
    still pending count as failures). The name is the line with the
    ERE `head` removed from its start and `tail` from its end, then, with `value`, the start of the rest that ERE matches
    (a quoted value up to its closing quote, whatever follows it). Its suite: with `separator`, the text before the first
    `separator` in the name (the rest is the name); else the current suite, or the program's default suite.
    """

    KINDS = ("pass", "fail", "skip", "suite-start", "suite-end", "total", "attempt", "settle", "skip-planned")

    def __init__(self, pattern, kind, head="", tail="", separator=None, suffix="", value=None):
        if kind not in self.KINDS:
            raise ValueError("unknown progress rule kind: %s" % kind)
        self.pattern, self.kind, self.head, self.tail, self.separator = pattern, kind, head, tail, separator
        self.value = value
        self.suffix = suffix  # added to a suite-start's name: `calc` of `Doc-tests calc` is the suite `calc (doctests)`


def _awk_string(text):
    return '"%s"' % text.replace("\\", "\\\\").replace('"', '\\"')


PROGRESS_HEAD = r'''# Live progress filter built by progon.adapters.junit.progress_program.
#
# Copies every input line to stdout unchanged (flushed per line) and keeps counts.tsv / failures.tsv under P (with
# SUFFIX before ".tsv"). A test is counted once by suite and name: a line repeated in the tool's final recap is not.

function writecounts(    i, s) {
	for (i = 1; i <= ns; i++) {
		s = order[i]
		printf "%s\t%d\t%d\t%d\t%s\n", s, pass[s], fail[s], skip[s], (s in done) ? 1 : "-" > cf
	}
	close(cf)
}

function suite(s) {
	if (!(s in seen)) {
		seen[s] = 1
		order[++ns] = s
		pass[s] = 0
		fail[s] = 0
		skip[s] = 0
	}
}

function record(s, name, kind,    key) {
	suite(s)
	key = s SUBSEP name
	if (key in counted)
		return
	counted[key] = 1
	if (kind == "pass")
		pass[s]++
	else if (kind == "skip")
		skip[s]++
	else if (kind == "skip-planned") {
		skip[s]++
		total++
		printf "%d\n", total > tf
		close(tf)
	}
	else {
		fail[s]++
		printf "%s\t%s\n", s, name >> ff
		close(ff)
	}
	writecounts()
}

# The failed tries still pending, in the order their tests first failed: `for (key in pending)` has no order (POSIX
# leaves it to the awk; gawk, mawk and busybox differ), and the order is the failures file's.
function settle(    i, key, parts) {
	for (i = 1; i <= np; i++) {
		key = porder[i]
		if (!(key in pending))
			continue
		split(key, parts, SUBSEP)
		record(parts[1], parts[2], "fail")
		delete pending[key]
	}
	np = 0
}

function strip(text, head, tail, value) {
	if (head != "")
		sub(head, "", text)
	if (tail != "")
		sub(tail, "", text)
	if (value != "" && match(text, value))
		text = substr(text, RSTART, RLENGTH)
	return text
}

BEGIN {
	cf = P "/counts" SUFFIX ".tsv"
	ff = P "/failures" SUFFIX ".tsv"
	tf = P "/total" SUFFIX ".tsv"
	total = 0
	ns = 0
	np = 0
	depth = 0
	printf "" > cf
	close(cf)
}

{
	print
	fflush()
	line = $0
'''


def progress_program(rules, default_suite="tests"):
    """An awk progress filter (docs/adapters.md, "Live progress") that applies `rules` to each line, first match wins.

    The finished column is 1 for a suite a `suite-end` rule closed, else "-".
    """
    body = []
    for rule in rules:
        name = "strip(line, %s, %s, %s)" % (_awk_string("^" + rule.head if rule.head else ""),
                                           _awk_string(rule.tail + "$" if rule.tail else ""),
                                           _awk_string(rule.value or ""))
        body.append("\tif (line ~ %s) {" % _awk_string(rule.pattern))
        body.append("\t\tname = %s" % name + (" %s" % _awk_string(rule.suffix) if rule.suffix else ""))
        if rule.kind == "settle":
            body += ["\t\tsettle()", "\t\tnext", "\t}"]
            continue
        if rule.kind == "total":
            body += ["\t\ttotal += name + 0", "\t\tprintf \"%d\\n\", total > tf", "\t\tclose(tf)"]
        elif rule.kind == "suite-start":
            body += ["\t\tstack[++depth] = name", "\t\tsuite(name)", "\t\twritecounts()"]
        elif rule.kind == "suite-end":
            body += ["\t\tif (depth > 0) {", "\t\t\tdone[stack[depth]] = 1", "\t\t\tdepth--", "\t\t}",
                     "\t\twritecounts()"]
        else:
            if rule.separator is not None:
                sep = _awk_string(rule.separator)
                body += ["\t\ti = index(name, %s)" % sep,
                         "\t\tif (i > 0) {",
                         "\t\t\ts = substr(name, 1, i - 1)",
                         "\t\t\tname = substr(name, i + length(%s))" % sep,
                         "\t\t} else",
                         "\t\t\ts = %s" % _awk_string(default_suite)]
            else:
                body.append("\t\ts = depth > 0 ? stack[depth] : %s" % _awk_string(default_suite))
            if rule.kind == "attempt":
                body.append("\t\tif (!((s SUBSEP name) in counted) && !((s SUBSEP name) in pending)) "
                            "{ pending[s SUBSEP name] = 1; porder[++np] = s SUBSEP name }")
            else:
                body += ["\t\tdelete pending[s SUBSEP name]", "\t\trecord(s, name, %s)" % _awk_string(rule.kind)]
        body += ["\t\tnext", "\t}"]
    return PROGRESS_HEAD + "\n".join(body) + "\n}\n\nEND {\n\tsettle()\n\twritecounts()\n}\n"
