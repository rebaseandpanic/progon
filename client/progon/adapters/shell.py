"""Shell adapter: scripts as tests, with TAP read when a script prints it.

Each script of the selection runs in `workdir`, one after another, with `sh <script>` (option `shell` changes
the interpreter): exit 0 passes it, anything else fails it, 124 is a timeout (`script_timeout_seconds`, default the
kind's `test_timeout_seconds`). Targets are script paths or shell globs relative to `workdir`
(`[kind.X.selection] default = ["tests/unit/*.sh"]`); the caller narrows by naming scripts. A script that prints TAP
(`ok 1 - name`, `not ok 2 - name`, `# SKIP`) is reported as its tests; one that does not, as one test named after
the script. What a script needs (an image built through the broker, a container started from it) it does itself,
or the kind's `prepare` does.

With option `junit` (globs relative to `workdir`, e.g. `["artifacts/test-results/*.xml"]`) the run's tests are
the test cases of the JUnit files the scripts wrote there, not the scripts: files that match before the first
script runs are removed, and after the last one every matching regular file is copied into the report directory
(`junit/<n>.xml`, `junit.tsv` maps n to the path). Every test case is a result of its own; a matching file that cannot be copied fails the collection. No matching file is a failed test `(junit)`; files without a
test case leave the run without an executed test, which is not green either. A script's non-zero exit is a failed
test `<script> (exit N)` when the JUnit files hold no failed test (else the exit reports those failures); a timeout
(124) and exit 127 (the script or a command it runs not found) are always failed tests.

Live progress: the runner counts finished scripts as it goes (counts.tsv, failures.tsv), no filter is needed.
"""

import re
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, quote

RESULTS_FILE = "shell.tsv"
LOG_DIR = "out"
# The script that runs now (path, log number, start), for a stop to name it: a row of RESULTS_FILE with the code
# STOPPED instead of an exit.
RUNNING_FILE = "running.tsv"
STOPPED = "stopped"
NOT_FOUND_EXIT = 127
TARGET_RE = re.compile(r"^[A-Za-z0-9_./*?\[\]+@%=,-]+$")  # a path or a glob: no spaces, quotes or `$`
TAP_RE = re.compile(r"^(not )?ok\b[ \t]*(\d+)?[ \t]*-?[ \t]*(.*)$")
DIRECTIVE_RE = re.compile(r"\s+#\s*(skip|todo)\b.*$", re.IGNORECASE)
TIMEOUT_EXIT = 124
TAIL_LINES = 30
SUITE = "scripts"  # the suite of the live counters


class ShellAdapter(Adapter):
    name = "shell"

    def validate_options(self, options, fail):
        allowed = {"shell", "script_timeout_seconds", "junit"}
        for key in options:
            if key not in allowed:
                fail(key, "unknown option (known: %s)" % ", ".join(sorted(allowed)))
        result = {"shell": ["sh"], "script_timeout_seconds": None, "junit": []}
        if "junit" in options:
            value = options["junit"]
            if (not isinstance(value, list) or not value
                    or not all(isinstance(p, str) and TARGET_RE.match(p) and not p.startswith("/")
                               and ".." not in p.split("/") for p in value)):
                fail("junit", "must be a non-empty list of file paths or globs relative to workdir, without spaces, "
                              "quotes or `..`, e.g. [\"artifacts/test-results/*.xml\"]")
            result["junit"] = list(value)
        if "shell" in options:
            value = options["shell"]
            if not isinstance(value, list) or not value or not all(isinstance(a, str) and a for a in value):
                fail("shell", "must be a non-empty command, e.g. [\"sh\", \"-e\"] or [\"bash\"]")
            result["shell"] = list(value)
        if "script_timeout_seconds" in options:
            value = options["script_timeout_seconds"]
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                fail("script_timeout_seconds", "must be a positive integer")
            result["script_timeout_seconds"] = value
        return result

    def validate_selection(self, selection, fail):
        for key in selection:
            if key != "default":
                fail(key, "unknown key (known: default)")
        default = selection.get("default")
        if not isinstance(default, list) or not default or not all(isinstance(p, str) and TARGET_RE.match(p)
                                                                      for p in default):
            fail("default", "must be a non-empty list of script paths or globs, e.g. [\"tests/unit/*.sh\"]")
        return {"default": list(default)}

    def parse_narrowing(self, args, profile):
        for token in args:
            if token.startswith("-"):
                raise UsageError("shell: unknown narrowing argument %s (name scripts or globs)" % token)
            if not TARGET_RE.match(token):
                raise UsageError("shell: %r is not a script path or glob (letters, digits and ._/*?[]+@%%=,- only)"
                                 % token)
        return {"targets": list(args) or list(profile.selection["default"])}

    def describe_selection(self, selection):
        return " ".join(selection["targets"])

    def test_fragment(self, profile, selection, ctx):
        report = ctx.report_dir
        limit = profile.options["script_timeout_seconds"] or profile.test_timeout_seconds
        patterns = " ".join(selection["targets"])  # checked against TARGET_RE: the shell expands the globs
        counts = '"$P/counts.tsv"'
        junit_globs = " ".join(profile.options["junit"])  # checked against TARGET_RE, relative, no `..`
        lines = [
            'R="%s"' % report,
            'mkdir -p "$R/%s" "$P"' % LOG_DIR,
        ]
        if junit_globs:
            # Reports left in the snapshot are not this run's: only files the scripts write count.
            lines.append(junit.clear_fragment(profile.options["junit"]))
        lines += [
            # after the clear: a stop finds the table only when no report of the snapshot is left (stop_fragment)
            ': > "$R/%s"; : > "$P/failures.tsv"' % RESULTS_FILE,
            "progon_shell_counts() { printf '%s\\t%d\\t%d\\t0\\t%d\\n' scripts \"$1\" \"$2\" \"$3\" > " + counts + "; }",
            "pass=0; fail=0; n=0; worst=0",
            "progon_shell_counts 0 0 0",
            "for f in %s; do" % patterns,
            "  n=$((n + 1)); log=\"$R/%s/$n.log\"; t0=$(date +%%s)" % LOG_DIR,
            "  printf '%%s\\t%%s\\t%%s\\n' \"$f\" \"$n\" \"$t0\" > \"$R/%s\"" % RUNNING_FILE,
            "  if [ ! -f \"$f\" ]; then",
            "    printf 'script not found: %s\\n' \"$f\" > \"$log\"; rc=127",
            "  elif command -v timeout >/dev/null 2>&1; then",
            "    timeout -k 5 %d %s \"$f\" > \"$log\" 2>&1; rc=$?" % (limit, quote(profile.options["shell"])),
            "  else",
            "    %s \"$f\" > \"$log\" 2>&1; rc=$?" % quote(profile.options["shell"]),
            "  fi",
            "  t1=$(date +%s)",
            "  printf '%s\\t%s\\t%s\\t%s\\n' \"$f\" \"$rc\" \"$((t1 - t0))\" \"$n\" >> \"$R/" + RESULTS_FILE + "\"",
            "  if [ \"$rc\" -eq 0 ]; then pass=$((pass + 1)); else fail=$((fail + 1)); worst=1;"
            " printf 'scripts\\t%s\\n' \"$f\" >> \"$P/failures.tsv\"; fi",
            "  progon_shell_counts \"$pass\" \"$fail\" 0",
            "  printf '%s: exit %s\\n' \"$f\" \"$rc\"",
            "done",
            "rm -f \"$R/%s\"" % RUNNING_FILE,
            "progon_shell_counts \"$pass\" \"$fail\" 1",
            "if [ \"$n\" -eq 0 ]; then printf 'no script matches: %s\\n'" + " %s; worst=1; fi" % quote([patterns]),
        ]
        if junit_globs:
            lines += junit.copy_fragment(profile.options["junit"])
        lines.append("printf '%%s\\n' \"$worst\" > \"%s\"" % ctx.exit_file)
        return "\n".join(lines)

    def stop_fragment(self, profile, selection, ctx):
        """The script the stop ended, as a row of the table with the code STOPPED (its output is a test's message),
        and the JUnit files the scripts wrote before the stop, copied as at the end of the fragment; only once the
        fragment has cleared the snapshot's (its table is there)."""
        table = quote(["%s/%s" % (ctx.report_dir, RESULTS_FILE)])
        running = quote(["%s/%s" % (ctx.report_dir, RUNNING_FILE)])
        lines = [
            "if [ -f %s ]; then" % table,
            # the script that ran, unless it had ended (its row is in the table: the stop came before the next began)
            "  if IFS='\t' read -r progon_f progon_n progon_t0 < %s; then" % running,
            "    progon_ended=",
            "    while IFS='\t' read -r progon_a progon_b progon_c progon_d; do"
            ' [ "$progon_d" = "$progon_n" ] && progon_ended=1; done < %s' % table,
            '    if [ -z "$progon_ended" ]; then',
            "      printf '%%s\\t%s\\t%%s\\t%%s\\n' \"$progon_f\" \"$(( $(date +%%s) - progon_t0 ))\" \"$progon_n\" >> %s"
            % (STOPPED, table),
            "    fi",
            "  fi",
        ]
        if profile.options["junit"]:
            # into a directory of its own (junit.STOP_DIR), marked done at its end: a copy the bound cuts short takes
            # nothing away from what the end of the scripts had copied
            stopped = "%s/%s" % (ctx.report_dir, junit.STOP_DIR)
            lines += ["  " + line for line in junit.copy_fragment(profile.options["junit"], stopped, ctx.report_dir)]
            lines.append("  : > %s" % quote(["%s/%s" % (stopped, junit.STOP_DONE)]))
        return lines + ["fi"]

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        table = report_dir / RESULTS_FILE
        if not table.is_file():
            return [], [], None
        scripts = []
        for row in table.read_text(errors="replace").splitlines():
            parts = row.split("\t")
            if len(parts) != 4:
                continue
            script, code, seconds, number = parts
            log = report_dir / LOG_DIR / (number + ".log")
            text = log.read_text(errors="replace") if log.is_file() else ""
            scripts.append((script, code if code == STOPPED else int(code), int(seconds) * 1000, text))
        timeout = options.get("script_timeout_seconds")
        if not options.get("junit"):
            tests = []
            for script, code, duration_ms, text in scripts:
                tests += parse_script(script, code, duration_ms, text, timeout)
            return tests, [], None
        return junit_tests(report_dir, options["junit"], scripts, timeout), [], None


def junit_tests(report_dir, globs, scripts, timeout_seconds=None):
    """The tests of a run with option `junit`: the JUnit files' test cases, plus the scripts that failed on their own."""
    tests, paths = junit.parse_copied(report_dir)
    failed = any(t["status"] == model.FAILED for t in tests)
    if not paths:
        tests.append(model.new_test("(junit)", model.FAILED, ["scripts"], message="no JUnit file matches %s after the "
                                    "scripts ran" % " ".join(globs), rawStatus="no-report"))
    for script, code, duration_ms, text in scripts:
        if code == STOPPED:
            tests.append(_script_failure(_stopped_name(script), script, code, text, timeout_seconds, duration_ms))
        elif code in (TIMEOUT_EXIT, NOT_FOUND_EXIT) or (code != 0 and not failed):
            name = script.rsplit("/", 1)[-1] + (" (timeout)" if code == TIMEOUT_EXIT else " (exit %d)" % code)
            tests.append(_script_failure(name, script, code, text, timeout_seconds, duration_ms))
    return tests


def parse_script(script, code, duration_ms, text, timeout_seconds=None):
    """The tests one script ran: its TAP points when it printed any, else the script itself."""
    points = tap_points(text)
    if points:
        tests = [model.new_test(name, status, [script], message=message, filePath=script, rawStatus="tap")
                 for name, status, message in points]
        if code == STOPPED:
            tests.append(_script_failure(_stopped_name(script), script, code, text, timeout_seconds, duration_ms))
        elif code != 0 and not any(t["status"] == model.FAILED for t in tests):
            tests.append(_script_failure("(exit %d)" % code, script, code, text, timeout_seconds, duration_ms))
        elif code == TIMEOUT_EXIT:
            tests.append(_script_failure("(timeout)", script, code, text, timeout_seconds, duration_ms))
        return tests
    base = script.rsplit("/", 1)[-1]
    suite = script.rsplit("/", 1)[0] if "/" in script else "."
    if code == 0:
        return [model.new_test(base, model.PASSED, [suite], duration_ms, filePath=script)]
    failure = _script_failure(_stopped_name(script) if code == STOPPED else base, script, code, text, timeout_seconds,
                              duration_ms)
    failure["suite"] = [suite]
    return [failure]


def _stopped_name(script):
    """`<script> (stopped)`: the test of a script a stop ended, in every mode."""
    return script.rsplit("/", 1)[-1] + " (stopped)"


def _script_failure(name, script, code, text, timeout_seconds, duration_ms):
    if code == STOPPED:
        # a stop of the run (a cancel, its timeout, a broker refusal that fails it) ended the script: its output
        # says how far it came
        tail = [l for l in text.splitlines() if l.strip()][-TAIL_LINES:]
        message = "the run was stopped while the script ran%s" % ((":\n" + "\n".join(tail)) if tail else "")
        raw = STOPPED
    elif code == TIMEOUT_EXIT:
        message = "the script did not finish in %s s" % (timeout_seconds or "the test timeout")
        raw = "timeout"
    else:
        tail = [l for l in text.splitlines() if l.strip()][-TAIL_LINES:]
        message = "exit %d%s" % (code, ("\n" + "\n".join(tail)) if tail else "")
        raw = "failed"
    return model.new_test(name, model.FAILED, [script], duration_ms, message=message, filePath=script, rawStatus=raw)


def tap_points(text):
    """[(name, status, message)] of the top-level TAP points in `text`; [] when it holds none.

    A `# SKIP` point is skipped, a `not ok ... # TODO` point passes (an expected failure). The `#` lines that
    follow a failed point are its message.
    """
    points = []
    for line in text.splitlines():
        match = TAP_RE.match(line)
        if match:
            failed, number, rest = match.groups()
            directive = re.search(r"#\s*(skip|todo)\b", rest, re.IGNORECASE)
            name = DIRECTIVE_RE.sub("", rest).strip() or ("test %s" % number if number else "test")
            if directive and directive.group(1).lower() == "skip":
                status = model.SKIPPED
            elif failed and not directive:
                status = model.FAILED
            else:
                status = model.PASSED
            points.append([name, status, []])
        elif points and line.startswith("#") and points[-1][1] == model.FAILED and len(points[-1][2]) < 10:
            points[-1][2].append(line.lstrip("# ").rstrip())
    return [(name, status, "\n".join(message) or None) for name, status, message in points]
