"""Rust adapter: cargo-nextest (the default) or `cargo test`.

Every run builds first: `cargo test --no-run --message-format json` with the run's cargo arguments and packages. Its
JSON names each test binary's package and target (the suites, as nextest names them: `calc`, `words::api`,
`words::bin/words`) and each compiler error's package: a build that fails is a test `(build)` per package with its own
first error and place, and nothing else runs.

nextest (`runner = "nextest"`): `cargo nextest run --profile progon` with progon's own configuration given as a tool
config (`--tool-config-file progon:<file>`): its `[profile.progon.junit]` writes the JUnit report to progon's scratch
directory, a test that passes a retry but is failed by `flaky-result = "fail"` is a failure there. The project's
`.config/nextest.toml` is not changed (nextest ranks the repository's configuration above a tool's; the `progon`
profile inherits the project's `[profile.default]`); a project that defines `[profile.progon]` itself is refused. The
report is read by the shared JUnit layer, and nextest's summary line must confirm it: no summary, fewer tests or
failures in the report (a per-test `junit` override), exit 100 without a failed test are a failed collection, never a
green run. Exit codes: 0, 100 (tests failed), 4 (no test selected: "no test executed"); any other is a failed
`nextest` stage with nextest's error. The ignored tests of the run come from `cargo nextest list --run-ignored only`
with the run's selection, with the message `ignored`.

nextest does not run doctests; with `doctests = true` (the default) `cargo test --doc` runs after it, with the same
cargo arguments, packages and name filters (a filterset of packages gives its packages; any other filterset, a target
selection, a partition other than the first leaves the step out). It is judged on its own: its failed doctests explain
its exit 101 only when cargo says nothing else; any other outcome of a planned step is a failed `doctests` stage.

`cargo test` (`runner = "cargo-test"`): libtest's human output (its JSON needs a nightly toolchain), with
`CARGO_TERM_QUIET=false`, checked against libtest's `test result:` counts.

Places: a failed test's place is the panic's, a path from the workspace root made one from the repository root (an
absolute path outside the repository is no place); a test that returns `Err` has none; a failed doctest's is its file
and the line its name gives. Caches: CARGO_HOME and CARGO_TARGET_DIR are in the grant's scratch directory.
"""

import fnmatch
import posixpath
import re
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, check_allowed, quote


LOG = "cargo.log"  # the console of the run, as it went: the build's, nextest's, then the doctests', or cargo test's
BUILD_FILE = "build.json"  # `cargo test --no-run --message-format json`: its artifacts and the compiler's messages
BUILD_LOG = "build.log"
BUILD_EXIT_FILE = "build-exit.txt"
NEXTEST_LOG = "nextest.log"
DOCTESTS_LOG = "doctests.log"
NEXTEST_EXIT_FILE = "nextest-exit.txt"
DOCTESTS_EXIT_FILE = "doctests-exit.txt"
IGNORED_FILE = "ignored.txt"  # `cargo nextest list --run-ignored only`: `<binary> <test>` per line
IGNORED_EXIT_FILE = "ignored-exit.txt"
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
# a filterset that only names packages (`package(calc) | package(words)`, `package(a) + package(b)`, `all()`): the
# doctests of those packages
PACKAGE_TERM_RE = re.compile(r"^package\(([^()]+)\)$")
UNION_RE = re.compile(r"\s*\|\s*|\s*\+\s*|\s+or\s+")
DEFAULT_ALLOW = ["filters", "-p", "-E", "--run-ignored"]
# cargo's target selection: with one, cargo runs no doctests, and `cargo test --doc` refuses it.
TARGET_FLAGS = ("--lib", "--bin", "--bins", "--example", "--examples", "--test", "--tests", "--bench", "--benches",
                "--all-targets")
# Flags progon sets itself or that change what progon reads (the output's format, the selection): never in a profile.
OWN_FLAGS = ("--profile", "-P", "--tool-config-file", "--color", "--message-format", "-T", "--message-format-version",
             "--no-tests", "--status-level", "--final-status-level", "--hide-progress-bar", "--show-progress",
             "--no-fail-fast", "--fail-fast", "--max-fail", "--doc", "--format", "-q", "--quiet", "--no-run", "-R", "--rerun",
             "--list-type", "--run-ignored", "-E", "--filterset", "--ignored", "--include-ignored", "--skip", "--exact",
             "--archive-file", "--cargo-metadata", "--binaries-metadata", "--", "-p", "--package",
             # a stress run repeats the tests: its summary and its report are not one run's
             "--stress-count", "--stress-duration")
# nextest's own flags (`cargo nextest run --help`, 0.9.152): `nextest_args`, not the cargo `args` the doctests get too.
NEXTEST_FLAGS = ("--partition", "--platform-filter", "--ignore-default-filter", "--config-file", "--user-config-file",
                 "--override-version-check", "--test-threads", "-j", "--retries", "--flaky-result",
                 "--debugger", "--tracer", "--no-capture", "--nocapture", "--failure-output", "--success-output",
                 "--no-output-indent", "--no-input-handler", "--max-progress-running", "--cargo-message-format",
                 "--cargo-quiet", "--cargo-verbose", "--build-jobs", "--workspace-remap", "--target-dir-remap",
                 "--build-dir-remap", "--archive-format", "--extract-to", "--extract-overwrite",
                 "--persist-extract-tempdir")
# cargo's flags (what the build, the tests and the doctests are of): `args`, the same for every step.
CARGO_FLAGS = ("--manifest-path", "--features", "-F", "--all-features", "--no-default-features", "--target",
               "--release", "-r", "--cargo-profile", "--target-dir", "--workspace", "--exclude", "--all", "--frozen",
               "--locked", "--offline", "--config", "-Z", "--timings", "--unit-graph", "--future-incompat-report",
               "--ignore-rust-version") + TARGET_FLAGS
# The `cargo nextest run` options nextest_args may hold (nextest 0.9.152), and whether each takes a value: no other
# form (an alias such as --filter-expr, a fused `-Eexpr`, a test name) passes, as it could change the run alone.
NEXTEST_ARGS = {"--partition": True, "--platform-filter": True, "--ignore-default-filter": False,
                "--config-file": True, "--user-config-file": True, "--override-version-check": False,
                "--test-threads": True, "-j": True, "--retries": True, "--flaky-result": True,
                "--debugger": True, "--tracer": True, "--no-capture": False, "--nocapture": False,
                "--failure-output": True, "--success-output": True, "--no-output-indent": False,
                "--no-input-handler": False, "--max-progress-running": True, "--cargo-quiet": False,
                "--cargo-verbose": False, "--build-jobs": True}
# The nextest flags `cargo nextest list` takes that change what is selected (with their value, if they take one).
LIST_FLAGS = {"--partition": True, "--platform-filter": True, "--ignore-default-filter": False,
              "--config-file": True, "--user-config-file": True, "--override-version-check": False}
NEXTEST_INSTALL = ('{ cargo nextest --version 2>/dev/null | progon_nextest_new_enough; } || { mkdir -p "$CARGO_HOME/bin" && '
                   'curl -LsSf https://get.nexte.st/latest/linux | tar zxf - -C "$CARGO_HOME/bin"; }')
BUILD_MESSAGE_LINES = 20
COUNTER = r"(\([^)]*\) +)?"  # an older nextest prints `(3/5)` after the time, `(───)` in its recap
# nextest's status of a test's end (cargo-nextest 0.9.152, reporter/displayer/imp.rs: status_str for a first attempt,
# `TRY n` and short_status_str for a later one): passed, failed, a failed try that may be retried.
PASS_STATUS = r"(TRY [0-9]+ PASS|PASS|LEAK|TIMEOUT-PASS)"
FAIL_STATUS = r"(FAIL \+ LEAK|FAIL|XFAIL|LEAK-FAIL|TIMEOUT|ABORT SIG [0-9]+|ABORT|SIG[A-Z0-9]+)"
ATTEMPT_STATUS = r"TRY [0-9]+ (FL\+LK|FAIL|XFAIL|LKFAIL|TMT|ABORT|SIG [0-9]+|[A-Z0-9]+)"

# libtest's human output
RUNNING_RE = re.compile(r"^\s+Running (?:unittests )?(\S+) \((.+)\)$")
DOC_TESTS_RE = re.compile(r"^\s+Doc-tests (\S+)$", re.MULTILINE)
TEST_RE = re.compile(r"^test (.+?) \.\.\. (ok|FAILED|ignored)(?:, (.*))?$")
RESULT_RE = re.compile(r"^test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored; (\d+) measured;")
SECTION_RE = re.compile(r"^---- (.+) stdout ----$")
DOCTEST_NAME_RE = re.compile(r"^(.+?) - .*\(line (\d+)\)$")
PANIC_RE = re.compile(r"^thread '.*?'(?: \(\d+\))? panicked at (.+?):(\d+):(\d+):?$")
# a `#[should_panic]` test that returned: the place is the test's
NO_PANIC_RE = re.compile(r"^note: test did not panic as expected(?: at (.+?):(\d+):(\d+))?$")
NOTE_RE = re.compile(r"^note: run with `RUST_BACKTRACE=")
# nextest's summary: `Summary [   1.025s] 21 tests run: 6 passed (1 flaky), 14 failed, 1 timed out, 2 skipped`
SUMMARY_RE = re.compile(r"^\s*Summary \[[^]]*\] +(\d+)(?:/(\d+))? tests? run: (.*)$")  # `5/21`: stopped early
# cargo's own error lines of a step that ran its tests: they say tests failed, nothing else (`--no-fail-fast` ends
# with `error: 1 target failed:` and the targets)
TEST_FAILED_RE = re.compile(r"^error: (doctest failed|test failed|\d+ targets? failed:)")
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
        index = 0
        while index < len(nextest_args):
            argument = nextest_args[index]
            flag, sep, _ = argument.partition("=")
            if re.fullmatch(r"-j\d+", argument):  # nextest's -jN: the threads, fused as its own help writes it
                index += 1
                continue
            takes = NEXTEST_ARGS.get(flag)
            if flag in CARGO_FLAGS:
                fail("nextest_args", "%s is cargo's: it goes in args (the build, the tests and the doctests take it)"
                     % flag)
            elif takes is None:
                # its alias, a fused short form, a test name: any of them would change the run alone
                fail("nextest_args", "%s is not a cargo nextest run option progon passes through (known: %s); the "
                     "narrowing is [kind.X.selection]'s" % (argument, ", ".join(sorted(NEXTEST_ARGS))))
            elif takes and not sep:
                index += 1
                if index >= len(nextest_args):
                    fail("nextest_args", "%s needs a value" % flag)
            elif not takes and sep:
                fail("nextest_args", "%s takes no value" % flag)
            index += 1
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
        """{"packages", "filtersets", "filters", "run_ignored", "doctest_packages", "doctests_note"} of `args`:
        `-p`/`--package SPEC`, `-E`/`--filterset EXPR` (nextest), `--run-ignored default|only|all`, and test name
        filters; the packages the doctests are of ([]: the workspace's, None: no doctest step) and what the selection's
        description says about them."""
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
        options = profile.options
        if result["filtersets"] and options["runner"] != "nextest":
            raise UsageError("rust: a filterset (-E) needs runner = \"nextest\"; cargo test takes name filters")
        if options["runner"] == "cargo-test" and len(result["filters"]) > 1:
            raise UsageError("rust: cargo test takes one name filter")
        result["doctest_packages"], result["doctests_note"] = None, None
        if options["runner"] == "nextest" and options["doctests"] and not any(_flag(a) in TARGET_FLAGS
                                                                             for a in options["args"]):
            packages, note = _doctest_packages(result["packages"], result["filtersets"])
            partition = _value_of(options["nextest_args"], "--partition")
            shard = re.match(r"^\w+:(\d+)/(\d+)$", partition or "")
            if packages is not None and partition and not (shard and shard.group(1) == "1"):
                packages, note = None, "(no doctests: partition %s; the first one has them)" % partition
            elif packages is not None and partition:
                note = "(the doctests: in partition %s)" % partition
            excluded = _excluded(options["args"])
            if packages and excluded:  # `--exclude` needs `--workspace`: the doctests' packages are named instead
                if any(not _plain_name(e) for e in excluded):
                    # a glob or a package ID: which named packages it leaves out is cargo's to say, not progon's
                    packages, note = None, "(no doctests: --exclude %s with named packages)" % " ".join(
                        sorted(e for e in excluded if not _plain_name(e)))
                else:
                    packages = [p for p in packages if _package_name(p) not in excluded]
                    if not packages:
                        packages, note = None, "(no doctests: the filterset's packages are excluded)"
            result["doctest_packages"], result["doctests_note"] = packages, note
        return result

    def describe_selection(self, selection):
        words = []
        for package in selection["packages"]:
            words += ["-p", package]
        for expression in selection["filtersets"]:
            words += ["-E", expression]
        if selection["run_ignored"]:
            words += ["--run-ignored", selection["run_ignored"]]
        words += selection["filters"]
        for note in (selection.get("doctests_note"), selection.get("default_filter_note")):
            if note:
                words.append(note)
        return " ".join(words)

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
        `.config/nextest.toml` (the workspace of the manifest cargo finds from workdir, or of `--manifest-path`), or
        the `--config-file` of nextest_args that replaces it. A `default-filter` there is noted: the doctests do not
        follow it."""
        if profile.options["runner"] != "nextest":
            return {}
        src = Path(src)
        workdir = src / profile.workdir if profile.workdir not in ("", ".") else src
        given = _value_of(profile.options["nextest_args"], "--config-file")
        if given is not None:
            path = workdir / given
        else:
            manifest = _value_of(profile.options["args"], "--manifest-path")
            found = workdir / manifest if manifest else _nearest_manifest(workdir, src)
            path = (_workspace_root(found, src) if found else workdir) / ".config" / "nextest.toml"
        document = _toml(path)
        profiles = (document or {}).get("profile")
        if isinstance(profiles, dict) and "progon" in profiles:
            raise UsageError("rust: %s defines [profile.progon], the nextest profile progon runs with; rename it"
                             % _shown(path, src))
        default = profiles.get("default") if isinstance(profiles, dict) else None
        if isinstance(default, dict) and default.get("default-filter") and selection.get("doctest_packages") \
                is not None:
            selection["default_filter_note"] = "(the doctests do not follow nextest's default-filter)"
        return {}

    def test_fragment(self, profile, selection, ctx):
        options = profile.options
        report = ctx.report_dir
        r = lambda name: quote([report + "/" + name])  # noqa: E731 - a report file, quoted
        # The whole workspace unless narrowed to packages (not cargo's own default-members).
        packages = [w for p in selection["packages"] for w in ("-p", p)] \
            or ([] if any(a in ("--workspace", "--all") for a in options["args"]) else ["--workspace"])
        manifest = _value_of(options["args"], "--manifest-path")
        build = ["cargo", "test", "--no-run", "--message-format", "json", "--color", "never"] + _for_cargo(options["args"]) \
            + packages
        if options["runner"] == "cargo-test" and not options["doctests"]:
            build.append("--tests")
        lines = [
            "mkdir -p %s" % quote([report]),
            "rm -f %s" % " ".join(r(f) for f in (LOG, BUILD_FILE, BUILD_LOG, BUILD_EXIT_FILE, NEXTEST_LOG,
                                                 DOCTESTS_LOG, NEXTEST_EXIT_FILE, DOCTESTS_EXIT_FILE, IGNORED_FILE, IGNORED_EXIT_FILE,
                                                 METADATA_FILE, VERSION_FILE, JUNIT_FILE)),
            'export PATH="$CARGO_HOME/bin:$PATH"',
            # The workspace's root, packages and targets: the suites of libtest's binaries, the places' root.
            "%s > %s 2>/dev/null || rm -f %s" % (quote(["cargo", "metadata", "--format-version", "1", "--no-deps"]
                                                       + (["--manifest-path", manifest] if manifest else [])),
                                                 r(METADATA_FILE), r(METADATA_FILE)),
        ]
        # The build first: its JSON names each test binary's package and target, each compiler error's package.
        steps = ["{ %s > %s; printf '%%s\\n' \"$?\" > %s; } 2>&1 | tee %s" % (quote(build), r(BUILD_FILE),
                                                                             r(BUILD_EXIT_FILE), r(BUILD_LOG))]
        built = "[ \"$(cat %s 2>/dev/null)\" = 0 ]" % r(BUILD_EXIT_FILE)
        ignored = {"only": ["--ignored"], "all": ["--include-ignored"]}.get(selection["run_ignored"], [])
        if options["runner"] == "cargo-test":
            argv = ["cargo", "test", "--no-fail-fast", "--color", "never"] + _for_cargo(options["args"]) + packages
            if not options["doctests"]:
                argv.append("--tests")
            libtest = selection["filters"] + ignored
            steps.append("if %s; then %s 2>&1; printf '%%s\\n' \"$?\" > %s; fi" % (
                built, quote(argv + (["--"] + libtest if libtest else [])), quote([ctx.exit_file])))
            lines += [
                "{ %s; } | progon_progress > %s" % ("\n".join(steps), r(LOG)),
                "if ! %s; then b=$(cat %s 2>/dev/null); printf '%%s\\n' \"${b:-1}\" > %s; fi" % (
                    built, r(BUILD_EXIT_FILE), quote([ctx.exit_file])),
            ]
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
            "if %s; then" % built,
            ' v=$(cargo nextest --version 2>/dev/null | head -n 1); printf \'%%s\\n\' "$v" > %s' % r(VERSION_FILE),
            " if ! printf '%%s\\n' \"$v\" | progon_nextest_new_enough; then printf '%%s\\n' %s > %s;"
            " echo \"progon: cargo-nextest ${v:-is missing}: needs %s or newer\"; else" % (
                TOO_OLD, r(NEXTEST_EXIT_FILE), ".".join(map(str, NEXTEST_MINIMUM))),
        ]
        if selection["run_ignored"] in (None, "default"):
            # The ignored tests the selection takes (`--run-ignored only` lists them), which the run skips.
            listing = ["cargo", "nextest", "list"] + common + _list_flags(options["nextest_args"]) \
                + ["--run-ignored", "only", "--message-format", "oneline"] + selection["filters"]
            nextest += ["  %s > %s; e=$?; printf '%%s\\n' \"$e\" > %s;" % (quote(listing), r(IGNORED_FILE),
                                                                         r(IGNORED_EXIT_FILE)),
                        "  if [ \"$e\" = 0 ]; then sed 's/^/%s/' %s; fi;" % (IGNORED_MARK, r(IGNORED_FILE))]
        else:
            nextest.append("  e=0;")
        nextest += ["  if [ \"$e\" = 0 ]; then %s; e=$?; fi;" % quote(run),
                    "  printf '%%s\\n' \"$e\" > %s; fi; fi" % r(NEXTEST_EXIT_FILE)]
        steps.append("{ %s; } 2>&1 | tee %s" % ("\n".join(nextest), r(NEXTEST_LOG)))
        doc_packages = _doc_packages(options, selection)
        if doc_packages is not None:
            # named packages: without --workspace/--all (with them cargo takes every member) and the excludes applied
            doc_args = _for_cargo([a for a in _without_excludes(options["args"]) if a not in ("--workspace", "--all")]
                                  if doc_packages else options["args"])
            doc = ["cargo", "test", "--doc", "--no-fail-fast", "--color", "never"] + doc_args \
                + ([w for p in doc_packages for w in ("-p", p)] or ["--workspace"])
            libtest = selection["filters"] + ignored
            steps.append("if %s; then { printf '%%s\\n' %s; %s 2>&1; printf '%%s\\n' \"$?\" > %s; } 2>&1 | tee %s; fi"
                         % (built, quote([DOCTESTS_MARK]), quote(doc + (["--"] + libtest if libtest else [])),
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
            "c=0; b=$(cat %s 2>/dev/null); if [ \"$b\" != 0 ]; then c=${b:-1}; fi" % r(BUILD_EXIT_FILE),
            "n=$(cat %s 2>/dev/null); case \"$n\" in ''|0|4|100) ;; %s) c=2 ;; *) if [ \"$c\" = 0 ]; then c=$n; fi ;;"
            " esac" % (r(NEXTEST_EXIT_FILE), TOO_OLD),
            "if [ -f %s ]; then d=$(cat %s); case \"$d\" in 0|101) ;; *) if [ \"$c\" = 0 ]; then c=${d:-1}; fi ;;"
            " esac; fi" % (r(DOCTESTS_EXIT_FILE), r(DOCTESTS_EXIT_FILE)),
            "printf '%%s\\n' \"$c\" > %s" % quote([ctx.exit_file]),
        ]
        return "\n".join(lines)

    def progress_awk(self):
        def rule(status, kind):
            return junit.ProgressRule(r"^ *%s \[" % status, kind, head=r" *%s \[[^]]*\] +%s" % (status, COUNTER),
                                      separator=" ")
        return junit.progress_program([
            # nextest: `PASS [   0.016s] calc tests::adds`; a retried test's failed try (`TRY 1 FAIL`) is pending
            # until a later try passes (`TRY 2 PASS`) or the tries are over (`Summary`, or the end of the stream).
            rule(PASS_STATUS, "pass"), rule(ATTEMPT_STATUS, "attempt"),
            junit.ProgressRule(r"^ *Summary \[", "settle"),
            rule(FAIL_STATUS, "fail"),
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
        selection = selection or {}
        workspace = Workspace.read(report_dir / METADATA_FILE)
        workspace.add_build(_read(report_dir / BUILD_FILE))
        build_code = _read(report_dir / BUILD_EXIT_FILE).strip()
        if build_code == "0" and workspace.build_corrupt:
            return [], [model.new_stage("build", "fail", "cargo test --no-run's JSON report has %d line(s) that are "
                                        "not cargo's messages: it is not whole" % workspace.build_corrupt,
                                        report_dir / BUILD_FILE)], None
        if build_code == "0" and not workspace.build_finished:
            # cargo ends its JSON with `build-finished`: without it, the binaries the build made are not all known
            return [], [model.new_stage("build", "fail", "cargo test --no-run exited 0, but its JSON report has no "
                                        "build-finished message: it is not whole", report_dir / BUILD_FILE)], None
        if build_code != "0":
            # Nothing ran: what is there to say is the build's.
            built = build_failures_of(workspace, _read(report_dir / BUILD_LOG))
            if built:
                return built, [], None
            return [], [model.new_stage("build", "fail", "cargo test --no-run exited %s: %s" % (
                build_code or "with no code", _error_line(_read(report_dir / BUILD_LOG)) or "no output"),
                report_dir / BUILD_LOG)], None
        if not workspace.packages:
            # the workspace's packages and targets are what the reports are checked against: without them, no
            # report is known to be whole
            return [], [model.new_stage("collection", "fail", "cargo metadata did not report the workspace (%s)" %
                                        METADATA_FILE, report_dir / METADATA_FILE)], None
        if options["runner"] == "cargo-test":
            log_path = report_dir / LOG
            log = _read(log_path)
            doc = options["doctests"] and not any(_flag(a) in TARGET_FLAGS for a in options["args"])
            tests, missing, _ = parse_libtest(log, workspace, binaries=workspace.test_binaries(),
                                              doc_crates=workspace.doc_crates(selection.get("packages") or [],
                                                                              options["args"]) if doc else [])
            stages = [model.new_stage("collection", "fail", missing, log_path)] if missing else []
            return tests, stages, None
        tests, stages = self._collect_nextest(report_dir, workspace, selection)
        doc_tests, doc_stages = self._collect_doctests(report_dir, workspace, options, selection)
        return tests + doc_tests, stages + doc_stages, None

    def _collect_nextest(self, report_dir, workspace, selection):
        log_path = report_dir / NEXTEST_LOG
        log = _read(log_path)
        code = _read(report_dir / NEXTEST_EXIT_FILE).strip()
        if code == TOO_OLD:
            version = _read(report_dir / VERSION_FILE).strip() or "no cargo-nextest"
            return [], [model.new_stage("nextest", "fail", "%s: progon needs cargo-nextest %s or newer" % (
                version, ".".join(map(str, NEXTEST_MINIMUM))), log_path)]
        if code not in ("0", "100", NO_TESTS_EXIT):
            return [], [model.new_stage("nextest", "fail", "cargo nextest exited %s: %s" % (
                code or "with no code (it did not finish)", _error_line(log) or "no output"), log_path)]
        tests = []
        path = report_dir / JUNIT_FILE
        if code == NO_TESTS_EXIT:
            unconfirmed = _summary_mismatch(log, [], code)
            if unconfirmed:
                return [], [model.new_stage("collection", "fail", unconfirmed, log_path)]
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
            unconfirmed = _summary_mismatch(log, tests, code)
            if unconfirmed:
                return tests, [model.new_stage("collection", "fail", unconfirmed, log_path)]
        if selection.get("run_ignored") in (None, "default"):
            # the run's ignored tests are the list's: a list that did not report leaves them unknown
            if _read(report_dir / IGNORED_EXIT_FILE).strip() != "0" or not (report_dir / IGNORED_FILE).is_file():
                return tests, [model.new_stage("collection", "fail", "the list of the run's ignored tests (cargo "
                                               "nextest list --run-ignored only) did not report", log_path)]
            listed = [l for l in _read(report_dir / IGNORED_FILE).splitlines() if l.strip()]
            shown = [l[len(IGNORED_MARK):] for l in log.splitlines() if l.startswith(IGNORED_MARK)]
            if listed != shown:
                # the list as the run showed it and as its file holds it differ: one of them is cut
                return tests, [model.new_stage("collection", "fail", "the list of the run's ignored tests holds %d, "
                                               "the run showed %d" % (len(listed), len(shown)), log_path)]
            tests += ignored_tests("\n".join(listed))
        return tests, []

    def _collect_doctests(self, report_dir, workspace, options, selection):
        packages = _doc_packages(options, selection)
        code_path = report_dir / DOCTESTS_EXIT_FILE
        log_path = report_dir / DOCTESTS_LOG
        if packages is None:
            return [], []
        if not code_path.is_file():
            # the step was meant to run: without its exit, its tests are not known to have been reported
            return [], [model.new_stage("doctests", "fail", "cargo test --doc did not report its exit", log_path)]
        log = _read(log_path).partition(DOCTESTS_MARK + "\n")[2]
        code = _read(code_path).strip()
        no_library = not DOC_TESTS_RE.search(log) and not workspace.has_doctests(packages)
        expected = [] if no_library else workspace.doc_crates(packages, options["args"] if not packages else [])
        tests, missing, outside = parse_libtest(log, workspace, doc_crates=expected)
        if missing:
            return tests, [model.new_stage("collection", "fail", missing, log_path)]
        results = sum(1 for line in log.splitlines() if RESULT_RE.match(line))
        if code == "0":
            if not results and not no_library:
                return tests, [model.new_stage("doctests", "fail", "cargo test --doc exited 0 without a test result",
                                               log_path)]
            return tests, []
        if code == "101":
            # cargo's own lines besides its doctests' failure (`Caused by:` a target's crash, an error) say more
            unexplained = [l for l in outside if not TEST_FAILED_RE.match(l)]
            if any(t["status"] == model.FAILED for t in tests) and not unexplained:
                return tests, []  # its doctests failed, and that is all cargo says
            if no_library and unexplained and all(l.startswith(NO_LIBRARY) for l in unexplained):
                return tests, []  # no selected package has a library: there is no doctest to run
        return tests, [model.new_stage("doctests", "fail", "cargo test --doc exited %s: %s" % (
            code or "with no code", _error_line(log) or "no output"), log_path)]


_NEW_ENOUGH = ("progon_nextest_new_enough() { awk -v want=%s '{ split($2, v, \".\"); split(want, w, \".\");"
               " for (i = 1; i <= 3; i++) { if (v[i] + 0 > w[i] + 0) exit 0; if (v[i] + 0 < w[i] + 0) exit 1 }"
               " exit 0 } END { if (NR == 0) exit 1 }'; }\n" % ".".join(map(str, NEXTEST_MINIMUM)))


def _flag(argument):
    return argument.split("=", 1)[0]


def _for_cargo(args):
    """`args` as cargo's own commands take them: nextest's `--cargo-profile X` is cargo's `--profile X`."""
    return [("--profile" + a[len("--cargo-profile"):]) if _flag(a) == "--cargo-profile" else a for a in args]


def _doc_packages(options, selection):
    """The packages of the run's doctest step ([]: the workspace's), or None for no doctest step."""
    if options["runner"] != "nextest" or not options["doctests"] \
            or any(_flag(a) in TARGET_FLAGS for a in options["args"]):
        return None
    if "doctest_packages" in selection:
        return selection["doctest_packages"]
    return None if selection.get("filtersets") else list(selection.get("packages") or [])


def _package_name(spec):
    """The package name of a cargo package spec: `calc`, `calc@0.1.0`, `calc:0.1.0`, `path+file:///x#calc@0.1.0`."""
    spec = spec.rsplit("#", 1)[-1] if "#" in spec else spec
    return re.split(r"[@:]", spec, 1)[0]


def _plain_name(spec):
    """Whether a spec is a bare package name (no glob, no version, no URL)."""
    return bool(re.fullmatch(r"[A-Za-z0-9_-]+", spec))


def _doctest_packages(packages, filtersets):
    """(the doctests' packages, a note for the description) of `-p` specs and filtersets."""
    if not filtersets:
        return list(packages), None
    named = _filterset_packages(filtersets)
    if named is None:
        return None, "(no doctests: a filterset)"
    if not named:  # all(): the packages -p names, or the workspace
        return list(packages), None
    if not packages:
        return named, None
    if not all(_plain_name(_package_name(p)) for p in packages) or not all(_plain_name(n) for n in named):
        return None, "(no doctests: a filterset)"
    both = [p for p in packages if _package_name(p) in named]  # the -p specs as given, version and all
    return (both, None) if both else (None, "(no doctests: the filterset and -p share no package)")


def _filterset_packages(filtersets):
    """The packages filtersets name, if each is a union (`|`, `+`, `or`, at any depth of parentheses) of `package(name)`
    and `all()` terms (several `-E` are one union too): [] when the union holds `all()`, else the names; None for any
    other expression."""
    terms_of = [_union_terms(expression) for expression in filtersets]
    if any(terms and "all()" in terms for terms in terms_of):
        return []  # several -E are one union: all() in one is all of them, whatever the others
    names = []
    for terms in terms_of:
        if terms is None:
            return None
        for term in terms:
            match = PACKAGE_TERM_RE.match(term)
            if not match or match.group(1).strip().startswith(("=", "~", "/", "#")):  # a matcher other than a name
                return None
            names.append(match.group(1).strip())
    return names


def _without_arguments(text):
    """`text` with what is inside each outermost pair of parentheses taken out: `package(and)` → `package()`."""
    out, depth = [], 0
    for char in text:
        if char == ")":
            depth -= 1
        if depth == 0:
            out.append(char)
        if char == "(":
            depth += 1
    return "".join(out)


def _union_terms(expression):
    """The terms of a union, parentheses taken apart at every depth; None for anything else at any depth (`&`, `-`,
    `not`, `and`)."""
    text = _unwrapped(expression)
    parts, depth, start, index = [], 0, 0, 0
    while index < len(text):
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif depth == 0:
            operator = re.match(r"\s*(\||\+)\s*|\s+or\s+", text[index:])
            if operator and (operator.group(1) or text[index].isspace()):
                parts.append(text[start:index])
                index += operator.end()
                start = index
                continue
        index += 1
    parts.append(text[start:])
    if len(parts) == 1:
        term = _unwrapped(parts[0])
        if term != parts[0].strip():
            return _union_terms(term)
        # an operator outside a predicate's argument (`package(and)` is a package named and)
        top = _without_arguments(term)
        return None if re.search(r"[&]|\bnot\b|\band\b|\s-\s", top) or not re.fullmatch(r"\w+\(\)", top) \
            else [term]
    terms = []
    for part in parts:
        inner = _union_terms(part)
        if inner is None:
            return None
        terms += inner
    return terms


def _unwrapped(text):
    """`text` without the parentheses around all of it."""
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for index, char in enumerate(text):
            depth += {"(": 1, ")": -1}.get(char, 0)
            if depth == 0 and index < len(text) - 1:
                return text  # `(a) | (b)`: the first parenthesis closes before the end
        text = text[1:-1].strip()
    return text


def _excluded(args):
    names, index = set(), 0
    while index < len(args):
        if args[index] == "--exclude" and index + 1 < len(args):
            names.add(args[index + 1])
            index += 1
        elif args[index].startswith("--exclude="):
            names.add(args[index].split("=", 1)[1])
        index += 1
    return names


def _without_excludes(args):
    out, index = [], 0
    while index < len(args):
        if args[index] == "--exclude":
            index += 2
            continue
        if not args[index].startswith("--exclude="):
            out.append(args[index])
        index += 1
    return out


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


def _toml(path):
    import tomllib
    try:
        document = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None  # none, or the tool says what is wrong with it
    return document if isinstance(document, dict) else None


def _nearest_manifest(directory, src):
    """The Cargo.toml cargo finds from `directory`: its own, else the nearest one above it within the snapshot."""
    directory, src = Path(directory), Path(src).resolve()
    while True:
        if (directory / "Cargo.toml").is_file():
            return directory / "Cargo.toml"
        if directory.resolve() == src or directory.parent == directory:
            return None
        directory = directory.parent


def _workspace_root(manifest, src):
    """The directory of the workspace `manifest` belongs to, as cargo finds it: the manifest's `package.workspace`,
    else the nearest directory from the manifest's up (within the snapshot) whose Cargo.toml has `[workspace]`, else
    the manifest's own."""
    manifest = Path(manifest)
    own = _toml(manifest) or {}
    package = own.get("package")
    given = package.get("workspace") if isinstance(package, dict) else None
    if isinstance(given, str):
        return manifest.parent / given
    if "workspace" in own:
        return manifest.parent
    directory = manifest.parent.parent
    src = Path(src).resolve()
    while manifest.parent.resolve() != src:
        document = _toml(directory / "Cargo.toml")
        if document is not None and "workspace" in document:
            return directory
        if directory.resolve() == src or directory.parent == directory:
            break
        directory = directory.parent
    return manifest.parent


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
    """The first `error` line of a log, else its last line."""
    lines = [l.strip() for l in log.splitlines() if l.strip()]
    return next((l for l in lines if l.startswith("error")), lines[-1] if lines else "")[:300]


def _summary_mismatch(log, tests, code):
    """Why nextest's report is not confirmed by its summary line (none, fewer tests or failures than it says, a failed
    run with no failure in the report), or None."""
    for line in log.splitlines():
        match = SUMMARY_RE.match(line)
        if not match:
            continue
        run, failing = int(match.group(1)), 0
        if match.group(2) and int(match.group(2)) > run:
            return "nextest ran %d of the %s tests it was to run: the run stopped before its end" % (run, match.group(2))
        for part in re.sub(r"\([^)]*\)", "", match.group(3)).split(","):
            count = re.match(r"\s*(\d+) (.+?)\s*$", part)
            if count and count.group(2) not in ("passed", "skipped"):
                failing += int(count.group(1))
        failed = sum(1 for t in tests if t["status"] == model.FAILED)
        if len(tests) != run or failed != failing:
            return ("nextest ran %d test(s), %d failing, but its JUnit report holds %d, %d failed (a junit setting of "
                    "the project's nextest configuration?)" % (run, failing, len(tests), failed))
        if code == "100" and not failed:
            return "nextest exited 100 (tests failed) but its report and its summary have no failed test"
        return None
    return "nextest exited %s without its summary line: its report is not known to be whole" % code


def ignored_tests(text):
    """Skipped records of `cargo nextest list --message-format oneline`: `<binary> <test>` per line."""
    tests = []
    for line in text.splitlines():
        binary, _, name = line.strip().partition(" ")
        if name:
            tests.append(model.new_test(name, model.SKIPPED, [binary], message="ignored", rawStatus="ignored"))
    return tests


class Workspace:
    """What cargo tells of the workspace: from `cargo metadata --no-deps` its root (from the repository's root, ending
    in `/`), each package's directory and targets; from the build's JSON each test binary's package and target and
    the compiler's errors by package."""

    def __init__(self, prefix="", packages=None):
        self.prefix, self.packages = prefix, packages or []
        self.binaries, self.errors, self.tests, self.build_finished = {}, [], set(), False
        self.build_corrupt = 0  # lines of the build's JSON that are not a JSON object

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
            packages.append({"name": package.get("name"), "id": package.get("id"),
                             "dir": "" if relative == "." else relative + "/", "abs": directory,
                             "member": package.get("id") in members, "targets": package.get("targets") or []})
        if root == REPO_ROOT or not root.startswith(REPO_ROOT + "/"):
            return cls("", packages)
        return cls(root[len(REPO_ROOT) + 1:] + "/", packages)

    def add_build(self, text):
        """The build's JSON messages: `compiler-artifact` with an executable (a test binary), `compiler-message` of
        level error."""
        import json
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            if not isinstance(message, dict):
                # cargo writes one JSON object a line, to this file alone: any other line is a report not whole
                self.build_corrupt += 1
                continue
            if message.get("reason") == "compiler-artifact" and message.get("executable"):
                self.binaries[message["executable"]] = (message.get("package_id"), message.get("target") or {})
                if (message.get("profile") or {}).get("test"):
                    self.tests.add(message["executable"])
            elif message.get("reason") == "build-finished":
                self.build_finished = bool(message.get("success"))
            elif message.get("reason") == "compiler-message":
                body = message.get("message") or {}
                if body.get("level") == "error":
                    span = next((s for s in body.get("spans") or [] if s.get("is_primary")), None)
                    place = (span["file_name"], int(span["line_start"])) if span else None
                    self.errors.append((message.get("package_id"), (body.get("rendered") or body.get("message")
                                                                    or "").rstrip(), place))

    def test_binaries(self):
        """The test binaries the build made (its artifacts of the test profile): each must report, by its file's name
        (`api-0123abcd`), unique to it."""
        return {posixpath.basename(path) for path in self.tests}

    def doc_crates(self, specs, args=()):
        """The crates whose doctests a doctest run of `specs` (`-p` specs; none: the workspace's members, less what
        `--exclude` of `args` names) reports: `Doc-tests <crate>` each. A spec is its package's name (`calc`,
        `calc@0.1.0`, `calc:0.1.0`, a package ID) or a glob of names, as cargo matches them. None without metadata."""
        if not self.packages:
            return None
        excluded = [_package_name(e) for e in _excluded(list(args))]
        names = [_package_name(spec) for spec in specs]
        crates = []
        for package in self.packages:
            name = package["name"] or ""
            if names and not any(fnmatch.fnmatchcase(name, n) for n in names):
                continue
            if not names and (not package["member"] or any(fnmatch.fnmatchcase(name, e) for e in excluded)):
                continue
            for target in package["targets"]:
                if target.get("doctest") and set(target.get("kind") or []) & {"lib", "rlib", "proc-macro"}:
                    crates.append((target.get("name") or "").replace("-", "_"))
        return crates

    def package_name(self, package_id):
        found = next((p for p in self.packages if p["id"] == package_id), None)
        if found:
            return found["name"]
        # `path+file:///work/repo/crates/calc#0.1.0`, `...#calc@0.1.0`, `registry+...#name@1.2.3`
        tail = (package_id or "").rsplit("#", 1)[-1]
        return tail.split("@", 1)[0] if "@" in tail else posixpath.basename((package_id or "").split("#", 1)[0])

    def place(self, path, line):
        """(file from the repository's root, line) of a path a tool printed: from the workspace's root, or absolute
        within the repository; an absolute path elsewhere (a dependency's source) is no place of the repository."""
        if path.startswith("/"):
            if path.startswith(REPO_ROOT + "/"):
                return path[len(REPO_ROOT) + 1:], line
            return None
        return self.prefix + path, line

    def suite(self, source, binary_path):
        """The suite of a libtest binary as nextest names it: from the build's artifact of that very binary (its
        package and target), else from metadata by the `Running` line's source file, else from the path. The package
        (`calc`) for a library's tests, `words::bin/words`, `words::example/x`, `words::bench/x` for those targets',
        `words::api` for an integration test."""
        artifact = self.binaries.get(binary_path)
        if artifact is None:  # a path cargo printed relative to its directory (a relative --target-dir): its file
            matching = [a for path, a in self.binaries.items()
                        if posixpath.basename(path) == posixpath.basename(binary_path)]
            artifact = matching[0] if len(matching) == 1 else None
        if artifact:
            return _target_suite(self.package_name(artifact[0]), artifact[1])
        binary = re.sub(r"-[0-9a-f]+$", "", posixpath.basename(binary_path))
        matching = [(package, target) for package in self.packages for target in package["targets"]
                    if (target.get("name") or "").replace("-", "_") == binary
                    and target.get("src_path") == posixpath.join(package["abs"], source)]
        if len(matching) == 1:
            return _target_suite(matching[0][0]["name"], matching[0][1])
        return _binary_suite(source, binary_path)

    def has_doctests(self, specs):
        """Whether a package `specs` select (`-p` specs; none: the workspace's members) has a library with
        doctests; True when the metadata is not known."""
        if not self.packages:
            return True
        names = [_package_name(spec) for spec in specs]
        for package in self.packages:
            if names and not any(fnmatch.fnmatchcase(package["name"] or "", n) for n in names):
                continue
            if not names and not package["member"]:
                continue
            for target in package["targets"]:
                if target.get("doctest") and set(target.get("kind") or []) & {"lib", "rlib", "proc-macro"}:
                    return True
        return False


def _target_suite(package, target):
    kinds = target.get("kind") or []
    for kind, label in (("bin", "bin/"), ("example", "example/"), ("bench", "bench/"), ("test", "")):
        if kind in kinds:
            return "%s::%s%s" % (package, label, target.get("name"))
    return package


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
    """The suite of a test binary without cargo's data: cargo's build directory (`.../build/<crate>/<hash>/out/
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


def parse_libtest(text, workspace=None, binaries=None, doc_crates=None):
    """(test records, what is missing or None, cargo's own lines outside the tests' sections) of libtest's human output
    (`cargo test`, `cargo test --doc`): each binary's `Running` line names the suite, a `Doc-tests <crate>` line the
    suite `<crate> (doctests)`; `test NAME ... ok|FAILED|ignored[, reason]`; a failed test's `---- NAME stdout ----`
    section, in its own binary's output, its message and place. Each binary's and crate's block must end with its
    `test result:` and hold the tests it counts (a quiet output's dots do not), and every binary of `binaries` (their
    files' names) and crate of `doc_crates` must have its block: else what is missing is said. The lines outside the
    sections are cargo's `error...` and `Caused by:` lines."""
    workspace = workspace or Workspace()
    results, sections, outside, blocks = [], {}, [], []
    suite, section = "tests", None
    for line in text.splitlines():
        running = RUNNING_RE.match(line)
        doc = DOC_TESTS_RE.match(line)
        if running or doc:
            suite = workspace.suite(running.group(1), running.group(2)) if running else "%s (doctests)" % doc.group(1)
            blocks.append({"suite": suite, "binary": posixpath.basename(running.group(2)) if running else None,
                           "crate": doc.group(1).replace("-", "_") if doc else None, "records": 0, "counted": None})
            section = None
            continue
        if not blocks and (RESULT_RE.match(line) or TEST_RE.match(line)):
            # libtest's lines without the `Running` or `Doc-tests` line cargo prints (a quiet cargo): still checked
            blocks.append({"suite": suite, "binary": None, "crate": None, "records": 0, "counted": None})
        block = len(blocks) - 1
        header = SECTION_RE.match(line)
        if header:
            section = (block, header.group(1))
            sections[section] = []
            continue
        if section is not None:
            if line == "failures:":
                section = None
            else:
                sections[section].append(line)
            continue
        if line.startswith(("error", "Caused by")):
            outside.append(line.strip())
        result = RESULT_RE.match(line)
        if result:
            if blocks:
                blocks[-1]["counted"] = (blocks[-1]["counted"] or 0) + sum(int(n) for n in result.groups())
            continue
        match = TEST_RE.match(line)
        if match:
            name = match.group(1)
            if name.endswith(" - should panic"):
                name = name[:-len(" - should panic")]
            if blocks:
                blocks[-1]["records"] += 1
            results.append((block, suite, name, match.group(1), match.group(2), match.group(3)))
    tests = []
    for block, suite, name, raw, outcome, reason in results:
        if outcome == "ok":
            tests.append(model.new_test(name, model.PASSED, [suite]))
        elif outcome == "ignored":
            tests.append(model.new_test(name, model.SKIPPED, [suite], message=reason or "ignored"))
        else:
            body = "\n".join(sections.get((block, name), sections.get((block, raw), [])))
            message, place = _failure_detail(body)
            doctest = DOCTEST_NAME_RE.match(name)
            if doctest:  # the panic is in the doctest's own text: its place is the doctest's line in the file
                place = (doctest.group(1), int(doctest.group(2)))
            fields = {"message": message or "failed", "trace": body.strip() or None}
            place = workspace.place(*place) if place else None
            if place:
                fields.update(filePath=place[0], line=place[1])
            tests.append(model.new_test(name, model.FAILED, [suite], **fields))
    problems = []
    for block in blocks:
        if block["counted"] is None:
            problems.append("%s has no test result (its output stopped, or is not libtest's)" % block["suite"])
        elif block["counted"] > block["records"]:
            problems.append("libtest counted %d test(s) in %s but its output lists %d (a quiet or changed output "
                            "format?)" % (block["counted"], block["suite"], block["records"]))
    seen_binaries = {b["binary"] for b in blocks if b["binary"]}
    for binary in sorted(set(binaries or ()) - seen_binaries):
        problems.append("the test binary %s of the build did not report" % binary)
    seen_crates = {b["crate"] for b in blocks if b["crate"]}
    for crate in sorted(set(doc_crates or ()) - seen_crates):
        problems.append("the doctests of %s did not report" % crate)
    return tests, "; ".join(problems) or None, outside


def build_failures_of(workspace, log):
    """A `(build)` failure per package the build's compiler errors belong to (the JSON's `package_id`), with its first
    error and place; a package cargo says it could not compile without an error of its own gets cargo's line."""
    tests, done = [], set()
    for package_id, message, place in workspace.errors:
        name = workspace.package_name(package_id)
        if name in done:
            continue
        done.add(name)
        fields = {"message": message or "the build failed"}
        shown = workspace.place(*place) if place else None
        if shown:
            fields.update(filePath=shown[0], line=shown[1])
        tests.append(model.new_test("(build)", model.FAILED, [name], **fields))
    for line in log.splitlines():
        crate = NOT_COMPILED_RE.match(line.strip())
        if crate and crate.group(1) not in done:
            done.add(crate.group(1))
            tests.append(model.new_test("(build)", model.FAILED, [crate.group(1)], message=line.strip()))
    return tests


# cargo's own error lines around a failed build or test run: not the compiler's error.
CARGO_ERRORS = ("error: could not compile", "error: command `", "error: test failed", "error: doctest failed",
                "error: no library targets found", "error: test run failed", "error: no tests to run",
                "error: failed to parse filterset")


def build_failures(text, workspace=None):
    """From a human log (the doctests', whose build is cargo's own): a `(build)` failure per package the compiler could
    not compile (`error: could not compile `calc``), with the first compiler error whose file is in its directory (a
    single package's: the first error)."""
    workspace = workspace or Workspace()
    lines = text.splitlines()
    crates = []
    for line in lines:
        crate = NOT_COMPILED_RE.match(line)
        if crate and crate.group(1) not in crates:
            crates.append(crate.group(1))
    if not crates:
        return []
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
                place = workspace.place(arrow.group(1), int(arrow.group(2)))
        errors.append(("\n".join(block).rstrip(), place))
    tests = []
    for crate in crates:
        directory = next((p["dir"] for p in workspace.packages if p["name"] == crate), None)
        own = [e for e in errors if e[1] and directory is not None
               and e[1][0].startswith(workspace.prefix + directory)]
        if not own and len(crates) == 1 and errors:
            own = errors
        message, place = own[0] if own else ("could not compile `%s`" % crate, None)
        fields = {"message": message}
        if place:
            fields.update(filePath=place[0], line=place[1])
        tests.append(model.new_test("(build)", model.FAILED, [crate], **fields))
    return tests
