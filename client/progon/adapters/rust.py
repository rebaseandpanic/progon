"""Rust adapter: cargo-nextest (the default) or `cargo test`.

nextest (`runner = "nextest"`): `cargo nextest run --profile progon` with progon's own configuration given as a tool
config (`--tool-config-file progon:<file>`): its `[profile.progon.junit]` writes the JUnit report to progon's scratch
directory and reports the ignored tests (`report-skipped = "ignored"`). The project's `.config/nextest.toml` is not
changed: nextest ranks the repository's configuration above a tool's, and the `progon` profile inherits the project's
`[profile.default]` (its retries, timeouts, overrides); a project that defines `[profile.progon]` itself is refused. The
report is read by the shared JUnit layer: one suite per test binary (`calc`, `words::api`), a retried test that passed
is flaky with its attempts. Exit codes (nextest's documented ones): 0, 100 (tests failed), 101 (the build failed), 4
(no test selected: the run is "no test executed", not a failure of the command), 94 (a filterset that does not parse).

nextest does not run doctests; with `doctests = true` (the default) `cargo test --doc` runs after it, with the same
packages and name filters, and its libtest output is read (a filterset, which libtest does not know, leaves the step
out). A package without a library has no doctests (`no library targets found` is not a failure).

`cargo test` (`runner = "cargo-test"`): its libtest output is read: libtest's JSON (`--format json`) needs
`-Z unstable-options`, a nightly toolchain, so the stable human output is what is read. No retries.

Places: a failed test's place is the panic's (`thread '...' panicked at crates/calc/src/lib.rs:37:9:`), a path from
the workspace root, made one from the repository root; a test that returns `Err` has no panic and no place. A failed
doctest's place is its file and the line its name gives (`src/lib.rs - half (line 14)`). A build that fails is a test
`(build)` with the compiler's first error and its place (`error[E0308]` at `--> file:line`).

Caches: CARGO_HOME and CARGO_TARGET_DIR are in the grant's scratch directory; the toolchain is the image's.
"""

import posixpath
import re
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, check_allowed, quote

LOG = "cargo.log"  # the console of the run: nextest's, then the doctests', or cargo test's
WORKSPACE_FILE = "workspace.txt"  # `cargo locate-project --workspace`: the root the tools' paths start from
JUNIT_FILE = "junit.xml"
NEXTEST_EXIT_FILE = "nextest-exit.txt"
NEXTEST_WROTE_REPORT = ("0", "100")  # exits after which nextest has written its JUnit report
DOCTESTS_MARK = "progon: cargo test --doc"
NO_LIBRARY = "error: no library targets found"
REPO_ROOT = "/work/repo"
NO_TESTS_EXIT = 4  # nextest: no test was selected
RUNNERS = ("nextest", "cargo-test")
RUN_IGNORED = ("default", "only", "all")
DEFAULT_ALLOW = ["filters", "-p", "-E", "--run-ignored"]
# Flags progon sets itself: a profile's `args` may not.
OWN_FLAGS = ("--profile", "--tool-config-file", "--color", "--message-format", "--no-tests", "--status-level",
             "--final-status-level", "--hide-progress-bar", "--no-fail-fast", "--doc", "--format")
NEXTEST_INSTALL = ('cargo nextest --version >/dev/null 2>&1 || { mkdir -p "$CARGO_HOME/bin" && '
                   'curl -LsSf https://get.nexte.st/latest/linux | tar zxf - -C "$CARGO_HOME/bin"; }')
BUILD_MESSAGE_LINES = 20
COUNTER = r"(\([^)]*\) +)?"  # an older nextest prints `(3/5)` after the time, `(───)` in its recap

# libtest's human output
RUNNING_RE = re.compile(r"^\s+Running (?:unittests )?\S+ \((.+)\)$")
DOC_TESTS_RE = re.compile(r"^\s+Doc-tests (\S+)$")
TEST_RE = re.compile(r"^test (.+?) \.\.\. (ok|FAILED|ignored)(?:, (.*))?$")
SECTION_RE = re.compile(r"^---- (.+) stdout ----$")
DOCTEST_NAME_RE = re.compile(r"^(.+?) - .*\(line (\d+)\)$")
PANIC_RE = re.compile(r"^thread '.*?'(?: \(\d+\))? panicked at (.+?):(\d+):(\d+):?$")
NOTE_RE = re.compile(r"^note: run with `RUST_BACKTRACE=")
# the compiler
ERROR_RE = re.compile(r"^error(\[E\d+\])?: (.+)$")
ARROW_RE = re.compile(r"^\s*--> (.+?):(\d+):(\d+)$")
NOT_COMPILED_RE = re.compile(r"^error: could not compile `([^`]+)`")


class RustAdapter(Adapter):
    name = "rust"
    console_file = LOG

    def validate_options(self, options, fail):
        allowed = {"runner", "args", "doctests", "install"}
        for key in options:
            if key not in allowed:
                fail(key, "unknown option (known: %s)" % ", ".join(sorted(allowed)))
        runner = options.get("runner", "nextest")
        if runner not in RUNNERS:
            fail("runner", "must be one of: %s" % ", ".join(RUNNERS))
        args = options.get("args", [])
        if not isinstance(args, list) or not all(isinstance(a, str) and a for a in args):
            fail("args", "must be a list of cargo arguments, e.g. [\"--workspace\", \"--all-features\"]")
        for argument in args:
            if argument.split("=", 1)[0] in OWN_FLAGS:
                fail("args", "%s is set by progon" % argument.split("=", 1)[0])
        doctests = options.get("doctests", True)
        if not isinstance(doctests, bool):
            fail("doctests", "must be true or false")
        install = options.get("install", NEXTEST_INSTALL if runner == "nextest" else "")
        if not isinstance(install, str):
            fail("install", "must be a shell command, or \"\" for none")
        return {"runner": runner, "args": list(args), "doctests": doctests, "install": install}

    def validate_selection(self, selection, fail):
        for key in selection:
            if key not in ("default", "allow"):
                fail(key, "unknown key (known: allow, default)")
        default = selection.get("default", [])
        if not isinstance(default, list) or not all(isinstance(a, str) and a for a in default):
            fail("default", "must be a list of narrowing arguments")
        allow = selection.get("allow", DEFAULT_ALLOW)
        if not isinstance(allow, list) or not all(a in DEFAULT_ALLOW for a in allow):
            fail("allow", "must be a list of: %s" % ", ".join(DEFAULT_ALLOW))
        return {"default": list(default), "allow": list(allow)}

    def parse_narrowing(self, args, profile):
        allow = profile.selection["allow"]
        if not args:
            return self._narrowing(profile.selection["default"], profile, allow=DEFAULT_ALLOW)
        return self._narrowing(args, profile, allow=allow)

    def _narrowing(self, args, profile, allow):
        """{"packages", "filtersets", "filters", "run_ignored"} of `args`: `-p`/`--package NAME`, `-E`/`--filterset
        EXPR` (nextest), `--run-ignored default|only|all`, and test name filters."""
        result = {"packages": [], "filtersets": [], "filters": [], "run_ignored": None}
        flags = {"-p": "packages", "--package": "packages", "-E": "filtersets", "--filterset": "filtersets",
                 "--run-ignored": "run_ignored"}
        index = 0
        while index < len(args):
            token = args[index]
            if token.startswith("-"):
                name, _, value = token.partition("=")
                if name not in flags:
                    raise UsageError("rust: unknown narrowing argument %s (known: -p, -E, --run-ignored, test name "
                                     "filters)" % name)
                check_allowed({"--package": "-p", "--filterset": "-E"}.get(name, name), allow, "rust")
                if not value:
                    index += 1
                    if index >= len(args):
                        raise UsageError("rust: %s needs a value" % name)
                    value = args[index]
                key = flags[name]
                if key == "run_ignored":
                    if value not in RUN_IGNORED:
                        raise UsageError("rust: --run-ignored takes one of: %s" % ", ".join(RUN_IGNORED))
                    result[key] = value
                else:
                    result[key].append(value)
            else:
                check_allowed("filters", allow, "rust")
                result["filters"].append(token)
            index += 1
        if result["filtersets"] and profile.options["runner"] != "nextest":
            raise UsageError("rust: a filterset (-E) needs runner = \"nextest\"; cargo test takes name filters")
        if profile.options["runner"] == "cargo-test" and len(result["filters"]) > 1:
            raise UsageError("rust: cargo test takes one name filter")
        return result

    def describe_selection(self, selection):
        words = []
        for package in selection["packages"]:
            words += ["-p", package]
        for expression in selection["filtersets"]:
            words += ["-E", expression]
        if selection["run_ignored"]:
            words += ["--run-ignored", selection["run_ignored"]]
        return " ".join(words + selection["filters"])

    def environment(self, profile, ctx):
        return {"CARGO_HOME": ctx.scratch_dir + "/cargo", "CARGO_TARGET_DIR": ctx.scratch_dir + "/target",
                "CARGO_TERM_COLOR": "never"}

    def preparation(self, profile, ctx):
        if not profile.options["install"]:
            return []
        return ['export PATH="$CARGO_HOME/bin:$PATH"; ' + profile.options["install"]]

    def snapshot_extras(self, profile, selection, src):
        """Refuse a project whose nextest configuration defines the profile progon writes its own into."""
        if profile.options["runner"] != "nextest":
            return {}
        import tomllib
        for path in sorted(Path(src).rglob(".config/nextest.toml")):
            if ".progon-run" in path.parts:
                continue
            try:
                document = tomllib.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                continue  # nextest itself says what is wrong with it
            if "progon" in (document.get("profile") or {}):
                raise UsageError("rust: %s defines [profile.progon], the nextest profile progon runs with; rename it"
                                 % path.relative_to(src).as_posix())
        return {}

    def test_fragment(self, profile, selection, ctx):
        options = profile.options
        report, exit_file = ctx.report_dir, ctx.exit_file
        # The whole workspace unless narrowed to packages (not cargo's own default-members).
        packages = [w for p in selection["packages"] for w in ("-p", p)] or ["--workspace"]
        lines = [
            'mkdir -p "%s"' % report,
            'export PATH="$CARGO_HOME/bin:$PATH"',
            # The root the panics' and the compiler's paths start from.
            'cargo locate-project --workspace --message-format plain > "%s/%s" 2>/dev/null || :' % (report,
                                                                                                    WORKSPACE_FILE),
        ]
        ignored = {"only": ["--ignored"], "all": ["--include-ignored"]}.get(selection["run_ignored"], [])
        if options["runner"] == "cargo-test":
            argv = ["cargo", "test", "--no-fail-fast", "--color", "never"] + options["args"] + packages
            if not options["doctests"]:
                argv.append("--tests")
            libtest = selection["filters"] + ignored
            lines.append("{ %s%s 2>&1; printf '%%s\\n' \"$?\" > \"%s\"; } | progon_progress > \"%s/%s\""
                         % (quote(argv), " -- " + quote(libtest) if libtest else "", exit_file, report, LOG))
            return "\n".join(lines)
        junit_path = "$W/rust-junit/" + JUNIT_FILE
        argv = ["cargo", "nextest", "run", "--profile", "progon", "--tool-config-file", "progon:$W/progon-nextest.toml",
                "--no-fail-fast", "--color", "never", "--hide-progress-bar", "--status-level", "pass",
                "--final-status-level", "none", "--no-tests", "fail"] + options["args"] + packages
        for expression in selection["filtersets"]:
            argv += ["-E", expression]
        if selection["run_ignored"]:
            argv += ["--run-ignored", selection["run_ignored"]]
        argv += selection["filters"]
        nextest = " ".join(quote([a]) if "$W" not in a else '"%s"' % a for a in argv)
        steps = ["%s 2>&1; printf '%%s\\n' \"$?\" > \"$W/nextest-exit\"" % nextest]
        if options["doctests"] and not selection["filtersets"]:
            doc = ["cargo", "test", "--doc", "--no-fail-fast", "--color", "never"] + options["args"] + packages
            libtest = selection["filters"] + ignored
            steps.append("printf '%%s\\n' %s; %s%s 2>&1; printf '%%s\\n' \"$?\" > \"$W/doctests-exit\""
                         % (quote([DOCTESTS_MARK]), quote(doc), " -- " + quote(libtest) if libtest else ""))
        lines += [
            'rm -rf "$W/rust-junit"; mkdir -p "$W/rust-junit"; rm -f "$W/doctests-exit"',
            "printf '[profile.progon.junit]\\npath = \"%%s\"\\nreport-skipped = \"ignored\"\\n' \"%s\" > "
            "\"$W/progon-nextest.toml\"" % junit_path,
            "{ %s; } | progon_progress > \"%s/%s\"" % ("; ".join(steps), report, LOG),
            'if [ -f "%s" ]; then cp "%s" "%s/%s"; fi' % (junit_path, junit_path, report, JUNIT_FILE),
            'cp "$W/nextest-exit" "%s/%s"' % (report, NEXTEST_EXIT_FILE),
            # No test selected is no test executed, not a failure of the command; the doctests' failure counts when
            # nextest's run passed; a package without a library has no doctests.
            'c=$(cat "$W/nextest-exit"); if [ "$c" = %d ]; then c=0; fi' % NO_TESTS_EXIT,
            'if [ -f "$W/doctests-exit" ]; then d=$(cat "$W/doctests-exit");'
            " if grep -q %s \"%s/%s\"; then d=0; fi;"
            ' if [ "$c" = 0 ] && [ "$d" != 0 ]; then c=$d; fi; fi' % (quote(["^" + NO_LIBRARY]), report, LOG),
            "printf '%%s\\n' \"$c\" > \"%s\"" % exit_file,
        ]
        return "\n".join(lines)

    def progress_awk(self):
        return junit.progress_program([
            # nextest: `PASS [   0.016s] calc tests::adds`; a retried test's failed try (`TRY 1 FAIL`) is pending
            # until a later try passes (`TRY 2 PASS`) or the tries are over (`Summary`, or the end of the stream).
            junit.ProgressRule(r"^ *(TRY [0-9]+ )?PASS \[", "pass", head=r" *(TRY [0-9]+ )?PASS \[[^]]*\] +" + COUNTER,
                               separator=" "),
            junit.ProgressRule(r"^ *TRY [0-9]+ FAIL \[", "attempt", head=r" *TRY [0-9]+ FAIL \[[^]]*\] +" + COUNTER,
                               separator=" "),
            junit.ProgressRule(r"^ *Summary \[", "settle"),
            junit.ProgressRule(r"^ *FAIL \[", "fail", head=r" *FAIL \[[^]]*\] +" + COUNTER, separator=" "),
            # the tests a run will run: nextest's `Starting 15 tests across 3 binaries (1 test skipped)`, libtest's
            # `running 11 tests` per binary (unindented: not the libtest lines nextest shows in a failure's output)
            junit.ProgressRule(r"^ *Starting [0-9]+ tests? across ", "total", head=r" *Starting ",
                               tail=r" tests? across .*"),
            junit.ProgressRule(r"^running [0-9]+ tests?$", "total", head="running ", tail=" tests?"),
            # libtest (cargo test, the doctests): `Running unittests src/lib.rs (.../calc-0123abcd)`, `Doc-tests calc`
            junit.ProgressRule(r"^ +Running ", "suite-start", head=r" +Running .*/", tail=r"-[0-9a-f]+\)"),
            junit.ProgressRule(r"^ +Doc-tests ", "suite-start", head=r" +Doc-tests "),
            junit.ProgressRule(r"^test .* \.\.\. ok$", "pass", head="test ", tail=r" \.\.\. ok"),
            junit.ProgressRule(r"^test .* \.\.\. FAILED$", "fail", head="test ", tail=r" \.\.\. FAILED"),
            junit.ProgressRule(r"^test .* \.\.\. ignored", "skip", head="test ", tail=r" \.\.\. ignored.*"),
        ], default_suite="tests")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        log_path = report_dir / LOG
        log = log_path.read_text(errors="replace") if log_path.is_file() else ""
        prefix = _workspace_prefix(report_dir / WORKSPACE_FILE)
        tests, stages = [], []
        if options["runner"] == "nextest":
            console, _, doctests = log.partition(DOCTESTS_MARK + "\n")
            path = report_dir / JUNIT_FILE
            exit_path = report_dir / NEXTEST_EXIT_FILE
            nextest_exit = exit_path.read_text().strip() if exit_path.is_file() else None
            if path.is_file():
                try:
                    tests += [_ignored(t) for t in junit.parse_file(path, locate=lambda f: _panic_place(f.text, prefix))
                              if t["status"] != model.SKIPPED or _narrowing_takes(selection, t)]
                except (OSError, ValueError, junit.ET.ParseError) as exc:
                    stages.append(model.new_stage("collection", "fail", "nextest's JUnit report cannot be read: %s"
                                                  % exc))
            else:
                tests += build_failures(console, prefix)
                if nextest_exit in NEXTEST_WROTE_REPORT:
                    # nextest ran its tests and said how they ended, yet its report is not there: the run's results
                    # are not whole, whatever the doctests add.
                    stages.append(model.new_stage("collection", "fail", "nextest exited %s but wrote no JUnit report"
                                                  % nextest_exit))
            if doctests and NO_LIBRARY not in doctests:
                tests += parse_libtest(doctests, prefix)
        else:
            tests += parse_libtest(log, prefix) + build_failures(log, prefix)
        return tests, stages, None


def _ignored(test):
    """nextest's JUnit names no `#[ignore = "..."]` reason, only its own `Skipped: test does not match the run-ignored
    option`: an ignored test's message is `ignored` (cargo test's output gives the reason)."""
    if test["status"] == model.SKIPPED:
        test["message"] = "ignored"
    return test


def _narrowing_takes(selection, test):
    """Whether a narrowed run takes an ignored test nextest reports as skipped: nextest reports every ignored test
    whatever the narrowing; one that the narrowing leaves out is not a test of this run. A filterset's is not known
    here: the narrowing then takes none."""
    selection = selection or {}
    if selection.get("filtersets") or selection.get("run_ignored") == "only":
        return False  # `--run-ignored only`: the skipped ones are the tests not ignored, which the run did not select
    filters = selection.get("filters") or []
    if filters and not any(f in test["name"] for f in filters):
        return False
    packages = selection.get("packages") or []
    crate = (test["suite"] or [""])[0].split("::")[0]
    return not packages or crate in packages or crate.replace("_", "-") in packages


def _workspace_prefix(path):
    """The workspace root as a path from the repository root, ending in `/` ("" for the root itself)."""
    try:
        manifest = Path(path).read_text(errors="replace").strip()
    except OSError:
        return ""
    root = posixpath.dirname(manifest)
    if root == REPO_ROOT or not root.startswith(REPO_ROOT + "/"):
        return ""
    return root[len(REPO_ROOT) + 1:] + "/"


def _panic_place(text, prefix):
    """(file, line) of the first panic in `text`, its path from the workspace root made one from the repository's."""
    for line in (text or "").splitlines():
        match = PANIC_RE.match(line.strip())
        if match:
            return prefix + match.group(1), int(match.group(2))
    return None


def _failure_detail(body):
    """(message, (file, line) or None) of a failed test's output section: the panic's text and place, else the first
    line of the output (a test that returned `Err` prints `Error: ...`)."""
    lines = body.splitlines()
    for index, line in enumerate(lines):
        match = PANIC_RE.match(line.strip())
        if match:
            text = []
            for rest in lines[index + 1:]:
                if not rest.strip() or NOTE_RE.match(rest.strip()):
                    break
                text.append(rest)
            return "\n".join(text), (match.group(1), int(match.group(2)))
    first = next((line.strip() for line in lines if line.strip()), "")
    return first, None


def _binary_suite(path):
    """The suite of a test binary as nextest names it: the crate for its unit tests (`calc`), `crate::target` for an
    integration test (`words::api`). cargo's build directory (`.../build/<crate>/<hash>/out/<binary>-<hash>`) names
    the crate; with an older layout (`.../deps/<binary>-<hash>`) the binary's name is all there is."""
    binary = re.sub(r"-[0-9a-f]+$", "", posixpath.basename(path))
    parts = path.split("/")
    package = parts[parts.index("build") + 1] if "build" in parts[:-1] else None
    if package is None:
        return binary
    if package.replace("-", "_") == binary:  # a lib's or bin's unit tests: the package, as nextest names it
        return package
    return "%s::%s" % (package, binary)


def parse_libtest(text, prefix=""):
    """Test records of libtest's human output (`cargo test`, `cargo test --doc`): each binary's `Running` line names
    the suite (the binary's name), a `Doc-tests <crate>` line the suite `<crate> (doctests)`; `test NAME ... ok|FAILED|
    ignored[, reason]`; a failed test's `---- NAME stdout ----` section its message and place."""
    results, sections = [], {}
    suite, section = "tests", None
    for line in text.splitlines():
        running = RUNNING_RE.match(line)
        doc = DOC_TESTS_RE.match(line)
        if running or doc:
            suite = _binary_suite(running.group(1)) if running else "%s (doctests)" % doc.group(1)
            section = None
            continue
        header = SECTION_RE.match(line)
        if header:
            section = (suite, header.group(1))
            sections[section] = []
            continue
        if section is not None:
            if line == "failures:":
                section = None
            else:
                sections[section].append(line)
            continue
        match = TEST_RE.match(line)
        if match:
            name = match.group(1)
            if name.endswith(" - should panic"):
                name = name[:-len(" - should panic")]
            results.append((suite, name, match.group(1), match.group(2), match.group(3)))
    tests = []
    for suite, name, raw, outcome, reason in results:
        if outcome == "ok":
            tests.append(model.new_test(name, model.PASSED, [suite]))
        elif outcome == "ignored":
            tests.append(model.new_test(name, model.SKIPPED, [suite], message=reason or None))
        else:
            body = "\n".join(sections.get((suite, raw), []))
            message, place = _failure_detail(body)
            doctest = DOCTEST_NAME_RE.match(name)
            if doctest:  # the panic is in the doctest's own text: its place is the doctest's line in the file
                place = (doctest.group(1), int(doctest.group(2)))
            fields = {"message": message or "failed", "trace": body.strip() or None}
            if place:
                fields.update(filePath=prefix + place[0], line=place[1])
            tests.append(model.new_test(name, model.FAILED, [suite], **fields))
    return tests


# cargo's own error lines around a failed build or test run: not the compiler's error.
CARGO_ERRORS = ("error: could not compile", "error: command `", "error: test failed", "error: doctest failed",
                "error: no library targets found", "error: test run failed", "error: no tests to run",
                "error: failed to parse filterset")


def build_failures(text, prefix=""):
    """A `(build)` failure per crate the compiler could not compile (`error: could not compile `calc``), with the
    compiler's first error: its lines up to the next diagnostic as the message, its `--> file:line` as the place."""
    lines = text.splitlines()
    crates = []
    for line in lines:
        crate = NOT_COMPILED_RE.match(line)
        if crate and crate.group(1) not in crates:
            crates.append(crate.group(1))
    if not crates:
        return []
    message, place = "the build failed", None
    for index, line in enumerate(lines):
        if ERROR_RE.match(line) and not line.startswith(CARGO_ERRORS):
            block = [line]
            for rest in lines[index + 1:index + BUILD_MESSAGE_LINES]:
                if ERROR_RE.match(rest) or rest.startswith(("warning:", "For more information")):
                    break
                block.append(rest)
                arrow = ARROW_RE.match(rest)
                if arrow and place is None:
                    place = (prefix + arrow.group(1), int(arrow.group(2)))
            message = "\n".join(block).rstrip()
            break
    tests = []
    for crate in crates:
        fields = {"message": message}
        if place:
            fields.update(filePath=place[0], line=place[1])
        tests.append(model.new_test("(build)", model.FAILED, [crate], **fields))
    return tests
