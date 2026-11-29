"""Rust adapter: cargo-nextest (the default) or `cargo test`.

nextest (`runner = "nextest"`): `cargo nextest run --profile progon` with progon's own configuration given as a tool
config (`--tool-config-file progon:<file>`): its `[profile.progon.junit]` writes the JUnit report to progon's scratch
directory, a test that passes a retry but is failed by `flaky-result = "fail"` is a failure there. The project's
`.config/nextest.toml` is not changed: nextest ranks the repository's configuration above a tool's, and the `progon`
profile inherits the project's `[profile.default]` (its retries, timeouts, overrides); a project that defines
`[profile.progon]` itself is refused. The report is read by the shared JUnit layer: one suite per test binary as
nextest names it (`calc`, `words::api`, `words::bin/words`), a retried test that passed is flaky with its attempts.
What nextest's summary line counts is checked against the report: a report that holds fewer tests or fewer failures
(a per-test `junit` override of the project) is a failed collection, not a greener run. Exit codes (nextest's
documented ones): 0, 100 (tests failed), 101 (the build failed), 4 (no test selected: "no test executed"); any other
(94: a filterset that does not parse, 104/105: a setup script) is a failed `nextest` stage with nextest's error.

The ignored tests of the run: `cargo nextest list --run-ignored only` with the run's selection names them (an ignored
test the narrowing leaves out is not one); the run's report holds no skipped test, these are its skipped ones, with
the message `ignored` (nextest does not give `#[ignore = "..."]` reasons). The list also builds the tests.

nextest does not run doctests; with `doctests = true` (the default) `cargo test --doc` runs after it, with the same
cargo arguments, packages and name filters, and its libtest output is read. A filterset (which libtest does not know)
or a target selection in `args` (`--lib`, `--tests`, ...: cargo runs no doctests with one either) leaves the step out.
Each step has its own log and exit, and is judged on its own: a step that fails without failing tests is a failed
stage of its own (`nextest`, `doctests`) whatever the other did. A package without a library has no doctests.

`cargo test` (`runner = "cargo-test"`): its libtest output is read: libtest's JSON (`--format json`) needs
`-Z unstable-options`, a nightly toolchain, so the stable human output is what is read (with `CARGO_TERM_QUIET=false`:
cargo's quiet mode prints a dot per test). The tests read are checked against libtest's `test result:` counts. No
retries.

Suites and places: the binary's suite comes from `cargo metadata` (its package and target kind), named as nextest
names it. A failed test's place is the panic's (`thread '...' panicked at crates/calc/src/lib.rs:37:9:`), a path
from the workspace root made one from the repository root (an absolute path outside the repository is no place); a
test that returns `Err` has no panic and no place. A failed doctest's place is its file and the line its name gives
(`src/lib.rs - half (line 14)`). A crate that does not compile is a test `(build)` with its own first compiler error
and place (`error[E0308]` at `--> file:line`), told apart by the package the error's file is in.

Caches: CARGO_HOME and CARGO_TARGET_DIR are in the grant's scratch directory; the toolchain is the image's.
"""

import fnmatch
import posixpath
import re
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, check_allowed, quote

LOG = "cargo.log"  # the console of the run, as it went: nextest's, then the doctests', or cargo test's
NEXTEST_LOG = "nextest.log"
DOCTESTS_LOG = "doctests.log"
NEXTEST_EXIT_FILE = "nextest-exit.txt"
DOCTESTS_EXIT_FILE = "doctests-exit.txt"
IGNORED_FILE = "ignored.txt"  # `cargo nextest list --run-ignored only`: `<binary> <test>` per line
METADATA_FILE = "metadata.json"  # `cargo metadata --no-deps`: the workspace's root, packages and targets
VERSION_FILE = "nextest-version.txt"
JUNIT_FILE = "junit.xml"
DOCTESTS_MARK = "progon: cargo test --doc"
IGNORED_MARK = "progon: ignored "
NO_LIBRARY = "error: no library targets found"
REPO_ROOT = "/work/repo"
NO_TESTS_EXIT = "4"  # nextest: no test was selected
TOO_OLD = "too-old"
# flaky-fail-status (a test failed by flaky-result = "fail" is a failure in the report): nextest 0.9.131
NEXTEST_MINIMUM = (0, 9, 131)
RUNNERS = ("nextest", "cargo-test")
RUN_IGNORED = ("default", "only", "all")
RUN_IGNORED_ALIASES = {"ignored-only": "only"}  # nextest's alias
# a filterset that only names packages (`package(calc) | package(words)`, `all()`): the doctests of those packages
PACKAGE_TERM_RE = re.compile(r"^package\(([^()]+)\)$")
DEFAULT_ALLOW = ["filters", "-p", "-E", "--run-ignored"]
# cargo's target selection: with one, cargo runs no doctests, and `cargo test --doc` refuses it.
TARGET_FLAGS = ("--lib", "--bin", "--bins", "--example", "--examples", "--test", "--tests", "--bench", "--benches",
                "--all-targets")
# Flags progon sets itself or that change what progon reads (the output's format, the selection): never in a profile.
OWN_FLAGS = ("--profile", "-P", "--tool-config-file", "--color", "--message-format", "-T", "--message-format-version",
             "--no-tests", "--status-level", "--final-status-level", "--hide-progress-bar", "--show-progress",
             "--no-fail-fast", "--fail-fast", "--doc", "--format", "-q", "--quiet", "--no-run", "-R", "--rerun",
             "--list-type", "--run-ignored", "-E", "--filterset", "--ignored", "--include-ignored", "--skip", "--exact",
             "--archive-file", "--cargo-metadata", "--binaries-metadata", "--", "-p", "--package")
# nextest's own flags (`cargo nextest run --help`, 0.9.152): `nextest_args`, not the cargo `args` the doctests get too.
NEXTEST_FLAGS = ("--partition", "--platform-filter", "--ignore-default-filter", "--config-file", "--user-config-file",
                 "--override-version-check", "--test-threads", "-j", "--retries", "--flaky-result", "--max-fail",
                 "--debugger", "--tracer", "--no-capture", "--nocapture", "--stress-count", "--stress-duration",
                 "--failure-output", "--success-output", "--no-output-indent", "--no-input-handler",
                 "--max-progress-running", "--cargo-message-format", "--cargo-quiet", "--cargo-verbose",
                 "--build-jobs", "--workspace-remap", "--target-dir-remap", "--build-dir-remap", "--archive-format",
                 "--extract-to", "--extract-overwrite", "--persist-extract-tempdir")
# The nextest flags `cargo nextest list` takes that change what is selected (with their value, if they take one).
LIST_FLAGS = {"--partition": True, "--platform-filter": True, "--ignore-default-filter": False,
              "--config-file": True, "--user-config-file": True, "--override-version-check": False}
NEXTEST_INSTALL = ('{ cargo nextest --version 2>/dev/null | progon_nextest_new_enough; } || { mkdir -p "$CARGO_HOME/bin" && '
                   'curl -LsSf https://get.nexte.st/latest/linux | tar zxf - -C "$CARGO_HOME/bin"; }')
BUILD_MESSAGE_LINES = 20
COUNTER = r"(\([^)]*\) +)?"  # an older nextest prints `(3/5)` after the time, `(───)` in its recap
# nextest's statuses of a test's end (its displayer: a signal's name, LEAK-FAIL with leak-timeout result = "fail",
# ABORT on Windows); PASS and LEAK (a pass that leaked handles) pass.
FAIL_STATUSES = r"(FAIL|TIMEOUT|LEAK-FAIL|ABORT|SIG[A-Z0-9]+)"
PASS_STATUSES = r"(PASS|LEAK)"

# libtest's human output
RUNNING_RE = re.compile(r"^\s+Running (?:unittests )?(\S+) \((.+)\)$")
DOC_TESTS_RE = re.compile(r"^\s+Doc-tests (\S+)$")
TEST_RE = re.compile(r"^test (.+?) \.\.\. (ok|FAILED|ignored)(?:, (.*))?$")
RESULT_RE = re.compile(r"^test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored; (\d+) measured;")
SECTION_RE = re.compile(r"^---- (.+) stdout ----$")
DOCTEST_NAME_RE = re.compile(r"^(.+?) - .*\(line (\d+)\)$")
PANIC_RE = re.compile(r"^thread '.*?'(?: \(\d+\))? panicked at (.+?):(\d+):(\d+):?$")
# a `#[should_panic]` test that returned: the place is the test's
NO_PANIC_RE = re.compile(r"^note: test did not panic as expected(?: at (.+?):(\d+):(\d+))?$")
NOTE_RE = re.compile(r"^note: run with `RUST_BACKTRACE=")
# nextest's summary: `Summary [   1.025s] 21 tests run: 6 passed (1 flaky), 14 failed, 1 timed out, 2 skipped`
SUMMARY_RE = re.compile(r"^\s*Summary \[[^]]*\] +(\d+) tests? run: (.*)$")
# the compiler
ERROR_RE = re.compile(r"^error(\[E\d+\])?: (.+)$")
ARROW_RE = re.compile(r"^\s*--> (.+?):(\d+):(\d+)$")
NOT_COMPILED_RE = re.compile(r"^error: could not compile `([^`]+)`")


class RustAdapter(Adapter):
    name = "rust"
    console_file = LOG

    def validate_options(self, options, fail):
        allowed = {"runner", "args", "nextest_args", "doctests", "install"}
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
            flag = _flag(argument)
            if flag in OWN_FLAGS:
                fail("args", "%s is set by progon or is a narrowing ([kind.X.selection])" % flag)
            if flag in NEXTEST_FLAGS:
                fail("args", "%s is nextest's: it goes in nextest_args (args are cargo's, the doctests get them too)"
                     % flag)
        nextest_args = options.get("nextest_args", [])
        if not isinstance(nextest_args, list) or not all(isinstance(a, str) and a for a in nextest_args):
            fail("nextest_args", "must be a list of cargo nextest run arguments, e.g. [\"--retries\", \"2\"]")
        if nextest_args and runner != "nextest":
            fail("nextest_args", "needs runner = \"nextest\"")
        for argument in nextest_args:
            if _flag(argument) in OWN_FLAGS:
                fail("nextest_args", "%s is set by progon or is a narrowing ([kind.X.selection])" % _flag(argument))
        doctests = options.get("doctests", True)
        if not isinstance(doctests, bool):
            fail("doctests", "must be true or false")
        install = options.get("install", NEXTEST_INSTALL if runner == "nextest" else "")
        if not isinstance(install, str):
            fail("install", "must be a shell command, or \"\" for none")
        return {"runner": runner, "args": list(args), "nextest_args": list(nextest_args), "doctests": doctests,
                "install": install}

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
        """{"packages", "filtersets", "filters", "run_ignored"} of `args`: `-p`/`--package SPEC`, `-E`/`--filterset
        EXPR` (nextest), `--run-ignored default|only|all`, and test name filters."""
        result = {"packages": [], "filtersets": [], "filters": [], "run_ignored": None}
        flags = {"-p": "packages", "--package": "packages", "-E": "filtersets", "--filterset": "filtersets",
                 "--run-ignored": "run_ignored"}
        index = 0
        while index < len(args):
            token = args[index]
            if token.startswith("-"):
                name, sep, value = token.partition("=")
                if name not in flags:
                    raise UsageError("rust: unknown narrowing argument %s (known: -p, -E, --run-ignored, test name "
                                     "filters)" % name)
                check_allowed({"--package": "-p", "--filterset": "-E"}.get(name, name), allow, "rust")
                if not sep:
                    index += 1
                    if index >= len(args):
                        raise UsageError("rust: %s needs a value" % name)
                    value = args[index]
                key = flags[name]
                if key == "run_ignored":
                    value = RUN_IGNORED_ALIASES.get(value, value)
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
        if result["filtersets"] and profile.options["doctests"]:
            # the doctests' packages, if the filtersets only name packages; else libtest cannot select the doctests
            # and the run has none (said in the selection's description)
            result["doctest_packages"] = _filterset_packages(result["filtersets"]) if not result["packages"] else None
        return result

    def describe_selection(self, selection):
        words = []
        for package in selection["packages"]:
            words += ["-p", package]
        for expression in selection["filtersets"]:
            words += ["-E", expression]
        if selection["run_ignored"]:
            words += ["--run-ignored", selection["run_ignored"]]
        if selection["filtersets"] and selection.get("doctest_packages", False) is None:
            words.append("(no doctests: a filterset)")
        return " ".join(words + selection["filters"])

    def environment(self, profile, ctx):
        # cargo's quiet mode (`term.quiet` of a cargo configuration) prints a dot per test, not the lines progon reads
        return {"CARGO_HOME": ctx.scratch_dir + "/cargo", "CARGO_TARGET_DIR": ctx.scratch_dir + "/target",
                "CARGO_TERM_COLOR": "never", "CARGO_TERM_QUIET": "false"}

    def preparation(self, profile, ctx):
        if not profile.options["install"]:
            return []
        return [_NEW_ENOUGH + 'export PATH="$CARGO_HOME/bin:$PATH"; ' + profile.options["install"]]

    def snapshot_extras(self, profile, selection, src):
        """Refuse a run whose nextest configuration defines the profile progon writes its own into: the workspace's
        `.config/nextest.toml`, or the `--config-file` of nextest_args that replaces it."""
        if profile.options["runner"] != "nextest":
            return {}
        import tomllib
        src = Path(src)
        workdir = src / profile.workdir if profile.workdir != "." else src
        given = _value_of(profile.options["nextest_args"], "--config-file")
        if given is not None:
            path = workdir / given
        else:
            manifest = _value_of(profile.options["args"], "--manifest-path")
            path = _workspace_root(workdir / manifest if manifest else workdir / "Cargo.toml", src) \
                / ".config" / "nextest.toml"
        try:
            document = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            return {}  # none, or nextest itself says what is wrong with it
        if "progon" in (document.get("profile") or {}):
            raise UsageError("rust: %s defines [profile.progon], the nextest profile progon runs with; rename it"
                             % _shown(path, src))
        return {}

    def test_fragment(self, profile, selection, ctx):
        options = profile.options
        report = ctx.report_dir
        r = lambda name: quote([report + "/" + name])  # noqa: E731 - a report file, quoted
        # The whole workspace unless narrowed to packages (not cargo's own default-members).
        packages = [w for p in selection["packages"] for w in ("-p", p)] or ["--workspace"]
        manifest = _value_of(options["args"], "--manifest-path")
        lines = [
            "mkdir -p %s" % quote([report]),
            "rm -f %s" % " ".join(r(f) for f in (LOG, NEXTEST_LOG, DOCTESTS_LOG, NEXTEST_EXIT_FILE, DOCTESTS_EXIT_FILE,
                                                 IGNORED_FILE, METADATA_FILE, VERSION_FILE, JUNIT_FILE)),
            'export PATH="$CARGO_HOME/bin:$PATH"',
            # The workspace's root, packages and targets: the suites of libtest's binaries, the places' root.
            "%s > %s 2>/dev/null || rm -f %s" % (quote(["cargo", "metadata", "--format-version", "1", "--no-deps"]
                                                       + (["--manifest-path", manifest] if manifest else [])),
                                                 r(METADATA_FILE), r(METADATA_FILE)),
        ]
        ignored = {"only": ["--ignored"], "all": ["--include-ignored"]}.get(selection["run_ignored"], [])
        if options["runner"] == "cargo-test":
            argv = ["cargo", "test", "--no-fail-fast", "--color", "never"] + options["args"] + packages
            if not options["doctests"]:
                argv.append("--tests")
            libtest = selection["filters"] + ignored
            lines.append("{ %s 2>&1; printf '%%s\\n' \"$?\" > %s; } | progon_progress > %s"
                         % (quote(argv + (["--"] + libtest if libtest else [])), quote([ctx.exit_file]), r(LOG)))
            return "\n".join(lines)
        config = ctx.scratch_dir + "/progon-nextest.toml"
        junit_dir = ctx.scratch_dir + "/rust-junit"
        common = ["--profile", "progon", "--tool-config-file", "progon:" + config, "--color", "never"] \
            + options["args"] + packages
        for expression in selection["filtersets"]:
            common += ["-E", expression]
        run = ["cargo", "nextest", "run"] + common + ["--no-fail-fast", "--hide-progress-bar", "--status-level",
                                                      "pass", "--final-status-level", "none", "--no-tests", "fail"] \
            + options["nextest_args"] + (["--run-ignored", selection["run_ignored"]] if selection["run_ignored"]
                                         else []) + selection["filters"]
        nextest = [
            'v=$(cargo nextest --version 2>/dev/null | head -n 1); printf \'%%s\\n\' "$v" > %s' % r(VERSION_FILE),
            "if ! printf '%%s\\n' \"$v\" | progon_nextest_new_enough; then printf '%%s\\n' %s > %s;"
            " echo \"progon: cargo-nextest ${v:-is missing}: needs %s or newer\"; else" % (
                TOO_OLD, r(NEXTEST_EXIT_FILE), ".".join(map(str, NEXTEST_MINIMUM))),
        ]
        if selection["run_ignored"] in (None, "default"):
            # The ignored tests the selection takes (`--run-ignored only` lists them), which the run skips.
            listing = ["cargo", "nextest", "list"] + common + _list_flags(options["nextest_args"]) \
                + ["--run-ignored", "only", "--message-format", "oneline"] + selection["filters"]
            nextest += [" %s > %s; e=$?;" % (quote(listing), r(IGNORED_FILE)),
                        " if [ \"$e\" = 0 ]; then sed 's/^/%s/' %s; fi;" % (IGNORED_MARK, r(IGNORED_FILE))]
        else:
            nextest.append(" e=0;")
        nextest += [" if [ \"$e\" = 0 ]; then %s; e=$?; fi;" % quote(run),
                    " printf '%%s\\n' \"$e\" > %s; fi" % r(NEXTEST_EXIT_FILE)]
        steps = ["{ %s; } 2>&1 | tee %s" % ("\n".join(nextest), r(NEXTEST_LOG))]
        doc_packages = packages
        if selection["filtersets"]:
            named = selection.get("doctest_packages")
            doc_packages = None if named is None else [w for p in named for w in ("-p", p)] or ["--workspace"]
        if options["doctests"] and doc_packages is not None and not any(_flag(a) in TARGET_FLAGS
                                                                        for a in options["args"]):
            doc = ["cargo", "test", "--doc", "--no-fail-fast", "--color", "never"] + options["args"] + doc_packages
            libtest = selection["filters"] + ignored
            steps.append("{ printf '%%s\\n' %s; %s 2>&1; printf '%%s\\n' \"$?\" > %s; } 2>&1 | tee %s"
                         % (quote([DOCTESTS_MARK]), quote(doc + (["--"] + libtest if libtest else [])),
                            r(DOCTESTS_EXIT_FILE), r(DOCTESTS_LOG)))
        lines += [
            _NEW_ENOUGH.strip(),
            "rm -rf %s; mkdir -p %s" % (quote([junit_dir]), quote([junit_dir])),
            "printf '[profile.progon.junit]\\npath = \"%%s\"\\nflaky-fail-status = \"failure\"\\n' %s > %s"
            % (quote([junit_dir + "/" + JUNIT_FILE]), quote([config])),
            "{ %s; } | progon_progress > %s" % ("\n".join(steps), r(LOG)),
            "if [ -f %s ]; then cp %s %s; fi" % (quote([junit_dir + "/" + JUNIT_FILE]),
                                                 quote([junit_dir + "/" + JUNIT_FILE]), r(JUNIT_FILE)),
            # Every step's outcome is read from its own exit and log (`collect`); an exit no step knows is the
            # run's exit.
            "c=0; n=$(cat %s 2>/dev/null); case \"$n\" in 0|4|100|101) ;; %s) c=2 ;; *) c=${n:-1} ;; esac"
            % (r(NEXTEST_EXIT_FILE), TOO_OLD),
            "if [ -f %s ]; then d=$(cat %s); case \"$d\" in 0|101) ;; *) if [ \"$c\" = 0 ]; then c=${d:-1}; fi ;;"
            " esac; fi" % (r(DOCTESTS_EXIT_FILE), r(DOCTESTS_EXIT_FILE)),
            "printf '%%s\\n' \"$c\" > %s" % quote([ctx.exit_file]),
        ]
        return "\n".join(lines)

    def progress_awk(self):
        return junit.progress_program([
            # nextest: `PASS [   0.016s] calc tests::adds`; a retried test's failed try (`TRY 1 FAIL`) is pending
            # until a later try passes (`TRY 2 PASS`) or the tries are over (`Summary`, or the end of the stream).
            junit.ProgressRule(r"^ *(TRY [0-9]+ )?%s \[" % PASS_STATUSES, "pass",
                               head=r" *(TRY [0-9]+ )?%s \[[^]]*\] +%s" % (PASS_STATUSES, COUNTER), separator=" "),
            junit.ProgressRule(r"^ *TRY [0-9]+ %s \[" % FAIL_STATUSES, "attempt",
                               head=r" *TRY [0-9]+ %s \[[^]]*\] +%s" % (FAIL_STATUSES, COUNTER), separator=" "),
            junit.ProgressRule(r"^ *Summary \[", "settle"),
            junit.ProgressRule(r"^ *%s \[" % FAIL_STATUSES, "fail",
                               head=r" *%s \[[^]]*\] +%s" % (FAIL_STATUSES, COUNTER), separator=" "),
            # the ignored tests the run skips (progon's list of them): skipped, and tests of the run's total
            junit.ProgressRule("^" + IGNORED_MARK, "skip-planned", head=IGNORED_MARK, separator=" "),
            # the tests a run will run: nextest's `Starting 15 tests across 3 binaries (1 test skipped)`, libtest's
            # `running 11 tests` per binary (unindented: not the libtest lines nextest shows in a failure's output)
            junit.ProgressRule(r"^ *Starting [0-9]+ tests? across ", "total", head=r" *Starting ",
                               tail=r" tests? across .*"),
            junit.ProgressRule(r"^running [0-9]+ tests?$", "total", head="running ", tail=" tests?"),
            # libtest (cargo test, the doctests): `Running unittests src/lib.rs (.../calc-0123abcd)` (the binary's
            # file: a library's and a binary's tests of one package are two binaries of the same name), `Doc-tests calc`
            junit.ProgressRule(r"^ +Running ", "suite-start", head=r" +Running .*/", tail=r"\)"),
            junit.ProgressRule(r"^ +Doc-tests ", "suite-start", head=r" +Doc-tests ", suffix=" (doctests)"),
            junit.ProgressRule(r"^test .* \.\.\. ok$", "pass", head="test ", tail=r" \.\.\. ok"),
            junit.ProgressRule(r"^test .* \.\.\. FAILED$", "fail", head="test ", tail=r" \.\.\. FAILED"),
            junit.ProgressRule(r"^test .* \.\.\. ignored", "skip", head="test ", tail=r" \.\.\. ignored.*"),
        ], default_suite="tests")

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        workspace = Workspace.read(report_dir / METADATA_FILE)
        if options["runner"] == "cargo-test":
            log_path = report_dir / LOG
            log = _read(log_path)
            tests, missing = parse_libtest(log, workspace)
            tests += build_failures(log, workspace)
            stages = []
            if missing:
                stages.append(model.new_stage("collection", "fail", missing, log_path))
            return tests, stages, None
        tests, stages = self._collect_nextest(report_dir, workspace, selection)
        doc_tests, doc_stages = self._collect_doctests(report_dir, workspace, selection, tests)
        return tests + doc_tests, stages + doc_stages, None

    def _collect_nextest(self, report_dir, workspace, selection):
        log_path = report_dir / NEXTEST_LOG
        log = _read(log_path)
        code = _read(report_dir / NEXTEST_EXIT_FILE).strip()
        if code == TOO_OLD:
            version = _read(report_dir / VERSION_FILE).strip() or "no cargo-nextest"
            return [], [model.new_stage("nextest", "fail", "%s: progon needs cargo-nextest %s or newer" % (
                version, ".".join(map(str, NEXTEST_MINIMUM))), log_path)]
        if code == "101":
            built = build_failures(log, workspace)
            if built:
                return built, []
        if code not in ("0", "100", NO_TESTS_EXIT):
            return [], [model.new_stage("nextest", "fail", "cargo nextest exited %s: %s" % (
                code or "with no code", _error_line(log) or "no output"), log_path)]
        tests = []
        path = report_dir / JUNIT_FILE
        if code in ("0", "100"):
            if not path.is_file():
                return [], [model.new_stage("collection", "fail", "nextest exited %s but wrote no JUnit report" % code,
                                            log_path)]
            try:
                tests = [t for t in junit.parse_file(path, locate=lambda f: _panic_place(f.text, workspace))
                         if t["status"] != model.SKIPPED]
            except (OSError, ValueError, junit.ET.ParseError) as exc:
                return [], [model.new_stage("collection", "fail", "nextest's JUnit report cannot be read: %s" % exc,
                                            log_path)]
            hidden = _summary_mismatch(log, tests)
            if hidden:
                return tests, [model.new_stage("collection", "fail", hidden, log_path)]
        tests += ignored_tests(_read(report_dir / IGNORED_FILE)) if (selection or {}).get("run_ignored") in (
            None, "default") else []
        return tests, []

    def _collect_doctests(self, report_dir, workspace, selection, nextest_tests):
        code_path = report_dir / DOCTESTS_EXIT_FILE
        if not code_path.is_file():
            return [], []
        log_path = report_dir / DOCTESTS_LOG
        log = _read(log_path).partition(DOCTESTS_MARK + "\n")[2]
        code = _read(code_path).strip()
        tests, missing = parse_libtest(log, workspace)
        if missing:
            return tests, [model.new_stage("collection", "fail", missing, log_path)]
        if code == "0" or any(t["status"] == model.FAILED for t in tests):
            return tests, []
        if code == "101":
            built = {t["suite"][0] for t in nextest_tests if t["name"] == "(build)"}
            failures = [t for t in build_failures(log, workspace) if t["suite"][0] not in built]
            if failures or built:
                return tests + failures, []
            if not DOC_TESTS_RE.search(log) and any(l.startswith(NO_LIBRARY) for l in log.splitlines()) \
                    and not workspace.has_doctests((selection or {}).get("doctest_packages")
                                                   or (selection or {}).get("packages") or []):
                return tests, []  # no selected package has a library: there is no doctest to run
        return tests, [model.new_stage("doctests", "fail", "cargo test --doc exited %s: %s" % (
            code or "with no code", _error_line(log) or "no output"), log_path)]


_NEW_ENOUGH = ("progon_nextest_new_enough() { awk -v want=%s '{ split($2, v, \".\"); split(want, w, \".\");"
               " for (i = 1; i <= 3; i++) { if (v[i] + 0 > w[i] + 0) exit 0; if (v[i] + 0 < w[i] + 0) exit 1 }"
               " exit 0 } END { if (NR == 0) exit 1 }'; }\n" % ".".join(map(str, NEXTEST_MINIMUM)))


def _flag(argument):
    return argument.split("=", 1)[0]


def _filterset_packages(filtersets):
    """The packages filtersets name, if each is `all()` or `package(name)` terms joined by `|`/`or` (several `-E` are
    one union too): [] for all of them, else the names; None for any other expression."""
    names = []
    for expression in filtersets:
        for term in re.split(r"\s*\|\s*|\s+or\s+", expression.strip()):
            term = term.strip()
            if term == "all()":
                return []
            match = PACKAGE_TERM_RE.match(term)
            if not match or match.group(1).startswith(("=", "~", "/", "#")):  # a matcher other than a name or glob
                return None
            names.append(match.group(1).strip())
    return names


def _value_of(args, flag):
    """The last value of `flag` in `args` (`--flag value` or `--flag=value`), or None."""
    value = None
    for index, argument in enumerate(args):
        if argument == flag and index + 1 < len(args):
            value = args[index + 1]
        elif argument.startswith(flag + "="):
            value = argument[len(flag) + 1:]
    return value


def _list_flags(nextest_args):
    """The flags of nextest_args `cargo nextest list` takes that change the selection, with their values."""
    kept, index = [], 0
    while index < len(nextest_args):
        argument = nextest_args[index]
        flag = _flag(argument)
        takes = LIST_FLAGS.get(flag)
        if takes is not None:
            kept.append(argument)
            if takes and "=" not in argument and index + 1 < len(nextest_args):
                index += 1
                kept.append(nextest_args[index])
        index += 1
    return kept


def _workspace_root(manifest, src):
    """The directory of the workspace `manifest` belongs to, as cargo finds it: the manifest's `package.workspace`,
    else the nearest directory from the manifest's up (within the snapshot) whose Cargo.toml has `[workspace]`, else
    the manifest's own."""
    import tomllib

    def table(path):
        try:
            return tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            return None

    manifest = Path(manifest)
    own = table(manifest) or {}
    given = (own.get("package") or {}).get("workspace")
    if isinstance(given, str):
        return manifest.parent / given
    directory = manifest.parent
    src = Path(src).resolve()
    while True:
        document = table(directory / "Cargo.toml")
        if document is not None and "workspace" in document:
            return directory
        if directory.resolve() == src or directory.parent == directory:
            return manifest.parent
        directory = directory.parent


def _shown(path, src):
    try:
        return Path(path).relative_to(src).as_posix()
    except ValueError:
        return str(path)


def _read(path):
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _error_line(log):
    """The first `error:` line of a log, else its last line."""
    lines = [l.strip() for l in log.splitlines() if l.strip()]
    return next((l for l in lines if l.startswith("error")), lines[-1] if lines else "")[:300]


def _summary_mismatch(log, tests):
    """What the JUnit report leaves out of nextest's summary line (the tests run, the failed ones), or None."""
    for line in log.splitlines():
        match = SUMMARY_RE.match(line)
        if not match:
            continue
        run, failing = int(match.group(1)), 0
        for part in re.sub(r"\([^)]*\)", "", match.group(2)).split(","):
            count = re.match(r"\s*(\d+) (.+?)\s*$", part)
            if count and count.group(2) not in ("passed", "skipped"):
                failing += int(count.group(1))
        failed = sum(1 for t in tests if t["status"] == model.FAILED)
        if len(tests) != run or failed != failing:
            return ("nextest ran %d test(s), %d failing, but its JUnit report holds %d, %d failed (a junit setting of "
                    "the project's nextest configuration?)" % (run, failing, len(tests), failed))
        return None
    return None


def ignored_tests(text):
    """Skipped records of `cargo nextest list --message-format oneline`: `<binary> <test>` per line."""
    tests = []
    for line in text.splitlines():
        binary, _, name = line.strip().partition(" ")
        if name:
            tests.append(model.new_test(name, model.SKIPPED, [binary], message="ignored", rawStatus="ignored"))
    return tests


class Workspace:
    """What `cargo metadata --no-deps` tells: the workspace's root (from the repository's root, ending in `/`), each
    package's directory from the workspace's root, and its targets."""

    def __init__(self, prefix="", packages=None):
        self.prefix, self.packages = prefix, packages or []

    @classmethod
    def read(cls, path):
        import json
        try:
            data = json.loads(Path(path).read_text(errors="replace"))
            root = data["workspace_root"].rstrip("/")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return cls()
        members = set(data.get("workspace_members") or [])
        packages = []
        for package in data.get("packages") or []:
            directory = posixpath.dirname(package.get("manifest_path") or "")
            relative = posixpath.relpath(directory, root) if directory.startswith(root) else directory
            packages.append({"name": package.get("name"), "dir": "" if relative == "." else relative + "/",
                             "abs": directory, "member": package.get("id") in members,
                             "targets": package.get("targets") or []})
        if root == REPO_ROOT or not root.startswith(REPO_ROOT + "/"):
            return cls("", packages)
        return cls(root[len(REPO_ROOT) + 1:] + "/", packages)

    def place(self, path, line):
        """(file from the repository's root, line) of a path a tool printed: from the workspace's root, or absolute
        within the repository; an absolute path elsewhere (a dependency's source) is no place of the repository."""
        if path.startswith("/"):
            if path.startswith(REPO_ROOT + "/"):
                return path[len(REPO_ROOT) + 1:], line
            return None
        return self.prefix + path, line

    def suite(self, source, binary_path):
        """The suite of a libtest binary as nextest names it, from the `Running` line's source file (from its
        package's directory) and binary: the package (`calc`) for a library's tests, `words::bin/words`,
        `words::example/x`, `words::bench/x` for those targets', `words::api` for an integration test."""
        binary = re.sub(r"-[0-9a-f]+$", "", posixpath.basename(binary_path))
        for package in self.packages:
            for target in package["targets"]:
                if (target.get("name") or "").replace("-", "_") != binary:
                    continue
                if target.get("src_path") != posixpath.join(package["abs"], source):
                    continue
                kinds = target.get("kind") or []
                for kind, label in (("bin", "bin/"), ("example", "example/"), ("bench", "bench/"), ("test", "")):
                    if kind in kinds:
                        return "%s::%s%s" % (package["name"], label, target["name"])
                return package["name"]
        return _binary_suite(source, binary_path)

    def package_of(self, path):
        """The package whose directory holds `path` (from the workspace's root), the deepest one."""
        found = None
        for package in self.packages:
            if path.startswith(package["dir"]) and (found is None or len(package["dir"]) > len(found["dir"])):
                found = package
        return found["name"] if found else None

    def has_doctests(self, specs):
        """Whether a package `specs` select (`-p` specs; none: the workspace's members) has a library with
        doctests; True when the metadata is not known."""
        if not self.packages:
            return True
        names = [spec.split("@", 1)[0] for spec in specs]
        for package in self.packages:
            if names and not any(fnmatch.fnmatchcase(package["name"] or "", n) for n in names):
                continue
            if not names and not package["member"]:
                continue
            for target in package["targets"]:
                if target.get("doctest") and set(target.get("kind") or []) & {"lib", "rlib", "proc-macro"}:
                    return True
        return False


def _panic_place(text, workspace):
    """(file, line) of the first panic in `text`."""
    for line in (text or "").splitlines():
        match = PANIC_RE.match(line.strip()) or NO_PANIC_RE.match(line.strip())
        if match and match.group(1):
            return workspace.place(match.group(1), int(match.group(2)))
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
        expected = NO_PANIC_RE.match(line.strip())
        if expected:
            return line.strip(), (expected.group(1), int(expected.group(2))) if expected.group(1) else None
    first = next((line.strip() for line in lines if line.strip()), "")
    return first, None


def _binary_suite(source, path):
    """The suite of a test binary without cargo's metadata: cargo's build directory (`.../build/<crate>/<hash>/out/
    <binary>-<hash>`) names the package; a binary's unit tests (`src/main.rs`, `src/bin/`) are `<package>::bin/
    <binary>`; with an older layout (`.../deps/<binary>-<hash>`) the binary's name is all there is."""
    binary = re.sub(r"-[0-9a-f]+$", "", posixpath.basename(path))
    parts = path.split("/")
    package = parts[parts.index("build") + 1] if "build" in parts[:-1] else None
    if package is None:
        return binary
    if source == "src/main.rs" or source.startswith("src/bin/"):
        return "%s::bin/%s" % (package, binary)
    if package.replace("-", "_") == binary:  # a library's unit tests: the package, as nextest names it
        return package
    return "%s::%s" % (package, binary)


def parse_libtest(text, workspace=None):
    """(test records, what is missing or None) of libtest's human output (`cargo test`, `cargo test --doc`): each
    binary's `Running` line names the suite, a `Doc-tests <crate>` line the suite `<crate> (doctests)`; `test NAME
    ... ok|FAILED|ignored[, reason]`; a failed test's `---- NAME stdout ----` section its message and place. The
    records are checked against the binaries' `test result:` counts: fewer (a quiet output's dots) is said."""
    workspace = workspace or Workspace()
    results, sections = [], {}
    suite, section, counted = "tests", None, 0
    for line in text.splitlines():
        running = RUNNING_RE.match(line)
        doc = DOC_TESTS_RE.match(line)
        if running or doc:
            suite = workspace.suite(running.group(1), running.group(2)) if running else "%s (doctests)" % doc.group(1)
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
        result = RESULT_RE.match(line)
        if result:
            counted += sum(int(n) for n in result.groups())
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
            tests.append(model.new_test(name, model.SKIPPED, [suite], message=reason or "ignored"))
        else:
            body = "\n".join(sections.get((suite, name), sections.get((suite, raw), [])))
            message, place = _failure_detail(body)
            doctest = DOCTEST_NAME_RE.match(name)
            if doctest:  # the panic is in the doctest's own text: its place is the doctest's line in the file
                place = (doctest.group(1), int(doctest.group(2)))
            fields = {"message": message or "failed", "trace": body.strip() or None}
            place = workspace.place(*place) if place else None
            if place:
                fields.update(filePath=place[0], line=place[1])
            tests.append(model.new_test(name, model.FAILED, [suite], **fields))
    missing = None
    if counted > len(tests):  # (fewer: a binary that stopped before its result line, which its exit tells)
        missing = ("libtest counted %d test(s) but its output lists %d (a quiet or changed output format?)"
                   % (counted, len(tests)))
    return tests, missing


# cargo's own error lines around a failed build or test run: not the compiler's error.
CARGO_ERRORS = ("error: could not compile", "error: command `", "error: test failed", "error: doctest failed",
                "error: no library targets found", "error: test run failed", "error: no tests to run",
                "error: failed to parse filterset")


def _compiler_errors(lines, workspace):
    """[(message, place or None)] of the compiler's errors in `lines`: each error's lines up to the next diagnostic,
    its first `--> file:line`."""
    errors = []
    for index, line in enumerate(lines):
        if not ERROR_RE.match(line) or line.startswith(CARGO_ERRORS):
            continue
        block, place = [line], None
        for rest in lines[index + 1:index + BUILD_MESSAGE_LINES]:
            if ERROR_RE.match(rest) or rest.startswith(("warning:", "For more information")):
                break
            block.append(rest)
            arrow = ARROW_RE.match(rest)
            if arrow and place is None:
                place = (arrow.group(1), int(arrow.group(2)))
        errors.append(("\n".join(block).rstrip(), place))
    return errors


def build_failures(text, workspace=None):
    """A `(build)` failure per package the compiler could not compile (`error: could not compile `calc``), with its
    own first error: the one whose file is in that package's directory (a single package's: the first error)."""
    workspace = workspace or Workspace()
    lines = text.splitlines()
    crates, said = [], {}
    for line in lines:
        crate = NOT_COMPILED_RE.match(line)
        if crate and crate.group(1) not in crates:
            crates.append(crate.group(1))
            said[crate.group(1)] = line.strip()
    if not crates:
        return []
    errors = _compiler_errors(lines, workspace)
    tests = []
    for crate in crates:
        own = [e for e in errors if e[1] and workspace.package_of(e[1][0]) == crate]
        if not own and len(crates) == 1 and errors:
            own = errors
        message, place = own[0] if own else (said[crate], None)
        fields = {"message": message}
        place = workspace.place(*place) if place else None
        if place:
            fields.update(filePath=place[0], line=place[1])
        tests.append(model.new_test("(build)", model.FAILED, [crate], **fields))
    return tests
