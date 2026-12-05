"""JVM stack adapter: Gradle or Maven (Surefire) running tests on the JUnit Platform (JUnit 5/6, Kotest, Spock 2).

One adapter for both builds: their results are the same JUnit XML files (read by the shared JUnit layer, the suite of
a test its class), the same failure places (the frame of the test's class in its stack) and the same retries; the
build differs in its command, its narrowing, its live progress and where its caches go.

- Gradle: `<gradlew or gradle> --no-daemon --continue --init-script <progon's> <task [--tests P]...>`. The init
  script changes no file of the project: every execution of a test stays a JUnit case of its own (progon tells a
  test's attempts by Gradle's own test name and executor), a task progon narrowed may match no test, and one line
  per finished test feeds the live progress and the check of the reports. The Gradle
  user home is in the run's scratch directory.
- Maven: `<mvnw or mvn> -B -fae <goals>` with the local repository in the run's scratch directory; a failed test does
  not stop the build, so Failsafe and the other modules still run. Surefire prints one line per finished test class
  (the progress moves per class) and one per failed test.

The reports are every `TEST-*.xml` JUnit file the run wrote (newer than a mark made before the build, or not there
before it), wherever the project puts them (Surefire's, Failsafe's,
Gradle's, a configured directory). A test source that fails to compile is a failure of its own, `(build)`, at the
place the compiler names; a step of the build that failed for another reason (a dependency, a forked JVM that
crashed or timed out, too many flaky tests) is a failed stage next to the test results.
"""

import os
import posixpath
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, check_allowed, quote, resource_text, split_flag

STREAM_FILE = "stream.log"
BUILDS = ("gradle", "maven")
IPV6_JVM_OPTION = "-Djava.net.preferIPv6Addresses=true"
# Gradle downloads in the daemon it forks for the build's JVM settings, which GRADLE_OPTS does not reach: on a network
# with IPv6 (the server's PROGON_NETWORK_IPV6) every JVM of the adapter's Gradle build gets the option through
# JAVA_TOOL_OPTIONS, after the profile's value. Only there, in the fragment's subshell: each JVM it reaches prints
# "Picked up JAVA_TOOL_OPTIONS" first on stderr, which a prepare step reading `java -version` would take for its answer.
GRADLE_IPV6 = ('if [ "${PROGON_NETWORK_IPV6:-}" = 1 ]; then JAVA_TOOL_OPTIONS="${JAVA_TOOL_OPTIONS:+$JAVA_TOOL_OPTIONS }%s"; '
               "export JAVA_TOOL_OPTIONS; fi" % IPV6_JVM_OPTION)

WRAPPERS = {"gradle": ("./gradlew", "gradle"), "maven": ("./mvnw", "mvn")}
INIT_SCRIPT = "jvm_init.gradle"
# The reports of earlier runs a snapshot may hold, in the builds' default places: removed before the run (a Gradle test
# task whose outputs are gone runs again). Whatever the run writes is found by its time, wherever it is.
STALE_REPORTS = ["\\(", "-path", "'*/build/test-results/*'", "-o", "-path", "'*/target/surefire-reports/*'", "-o", "-path",
                 "'*/target/failsafe-reports/*'", "\\)", "-name", "'TEST-*.xml'"]
START_MARK = "jvm-start"
BEFORE = "jvm-before.txt"  # the reports in the tree before the build: `cksum` lines
PREPARE_FAILED = "jvm-prepare-failed.txt"  # what the runner could not do before the build (clear, list the reports)
TASKS_FILE = "jvm-tasks.tsv"  # the Gradle test tasks that ran: path, project directory, narrowed (1/0)
PROJECTS_FILE = "jvm-projects.tsv"  # the Gradle projects: path, directory
GRADLE_MARKERS = ("settings.gradle.kts", "settings.gradle", "build.gradle.kts", "build.gradle")
PROGRESS_AWK = "jvm_progress.awk"
SOURCE_EXTENSIONS = (".java", ".kt", ".groovy", ".scala")
SOURCE_ROOT_RE = re.compile(r"(?:^|/)src/[^/]+/(?:java|kotlin|groovy|scala)/")
MAX_SOURCES = 50000
PROGRESS_HEAD = "PROGON-TEST "
DEFAULT_ALLOW = ["tests", "modules"]
BUILD_MESSAGE_LINES = 10
STAGE_REASON_MAX = 300
NO_TEST = "!*"  # Surefire's -Dtest that excludes every test
# Maven options that take away the console lines progon checks the reports against (or send them elsewhere)
MAVEN_QUIET = ("-q", "--quiet", "-l", "--log-file")
# What the builds say of a step that failed for its tests (explained by the failed tests) or for compilation
# (explained by the (build) failures).
TEST_FAILURE_MARKS = ("There were failing tests", "There are test failures")
GRADLE_TASK_RE = re.compile(r"^Execution failed for task '([^']+)'")
MAVEN_GOAL_RE = re.compile(r"^Failed to execute goal (\S+) \(([^)]*)\) on project ([^:\s]+):?")
COMPILE_STEP_RE = re.compile(r"(?:^|:)(?:test)?[cC]ompile\w*$")  # compileTestJava, testCompile, compileTests
# The failures Surefire and Failsafe only log when Maven ignores test failures.
MAVEN_LOGGED_RE = re.compile(r"^(?:\[ERROR\] )?(There was a timeout in the fork|There (?:is|are) \d+ flakes? and "
                             r"failOnFlakeCount is set to \d+\.)")
MAVEN_HELP_RE = re.compile(r" -> \[Help \d+\]$")
MAVEN_EXECUTION_RE = re.compile(r"^\[INFO\] --- (surefire|failsafe):\S+ \(([^)]*)\) @ (\S+) ---$")
MAVEN_CLASS_RE = re.compile(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+), Skipped: (\d+).* -- in (\S+)$")
MAVEN_TOTAL_RE = re.compile(r"^\[(?:INFO|WARNING|ERROR)\] Tests run: (\d+), Failures: (\d+), Errors: (\d+), "
                            r"Skipped: (\d+)(?:, Flakes: \d+)?$")
GRADLE_TEST_RE = re.compile(r"^PROGON-TEST (SUCCESS|FAILURE|SKIPPED) (\S+) (\S+) (\S+) > (.*)$")
LISTENER_STATUS = {"SUCCESS": model.PASSED, "FAILURE": model.FAILED, "SKIPPED": model.SKIPPED}
# Compiler errors, as the builds print them: javac (Gradle; Maven's `[ERROR] file:[line,column]`), kotlinc
# (`e: file:///...:line:column`), groovyc (`file: line: message`, Gradle and gmavenplus).
COMPILER_RES = (
    re.compile(r"^(?:\[ERROR\] )?(/work/repo/[^:\n]+\.java):(\d+): error: (.*)$"),
    re.compile(r"^(?:\[ERROR\] )?(/work/repo/[^:\n]+\.java):\[(\d+),\d+\] (.*)$"),
    re.compile(r"^(?:\[ERROR\] )?e: file://(/work/repo/[^:\n]+\.kt):(\d+):\d+ (.*)$"),
    re.compile(r"^(?:\[ERROR\] )?(/work/repo/[^:\n]+\.groovy): (\d+): (.*)$"),
)


def _detect(names, prefix):
    """The build of the snapshot's workdir (`prefix`, "" or ending in "/"), from the snapshot's paths `names`: gradle
    (a settings or build script), maven (a pom.xml); None when it has neither or both."""
    gradle = any(prefix + name in names for name in GRADLE_MARKERS)
    maven = prefix + "pom.xml" in names
    if gradle == maven:
        return None
    return "gradle" if gradle else "maven"


def _report_files():
    """The `find` arguments of the JUnit report files of a build, wherever it writes them."""
    return ["-name", "'TEST-*.xml'"]


def _keep_function(report):
    """The runner's `progon_jvm_keep FILE`: true for a JUnit report the run wrote. It holds a `<testsuite` (not a
    resource file of that name), and it is newer than the mark made before the build, or was not there before it, or
    changed since (its `cksum`: a file rewritten in the mark's own clock tick is no newer than it). A file it cannot
    read, or cannot sum, and a listing it cannot read, are listed in junit-failed.txt: the collection then fails
    rather than miss a report. The path goes to awk through the environment, never as text awk would read escapes in."""
    before = "%s/%s" % (report, BEFORE)
    failed = "%s/junit-failed.txt" % report
    return "\n".join([
        "progon_jvm_keep() {",
        "  grep -q '<testsuite' \"$1\"; progon_rc=$?",
        '  if [ "$progon_rc" -gt 1 ]; then printf \'unreadable: %%s\\n\' "$1" >> "%s"; return 1; fi' % failed,
        '  [ "$progon_rc" -eq 0 ] || return 1',
        '  [ "$1" -nt "%s/%s" ] && return 0' % (report, START_MARK),
        "  if ! progon_was=$(PROGON_J=\"$1\" awk '{c = $1 \" \" $2; p = $0; sub(/^[^ ]+ [^ ]+ /, \"\", p); "
        "if (p == ENVIRON[\"PROGON_J\"]) { print c; exit }}' \"%s\"); then" % before,
        '    printf \'cannot read the listing of earlier reports for %%s\\n\' "$1" >> "%s"; return 1' % failed,
        "  fi",
        '  [ -z "$progon_was" ] && return 0',
        '  if ! progon_now=$(cksum < "$1"); then printf \'cannot sum: %%s\\n\' "$1" >> "%s"; return 1; fi' % failed,
        "  [ \"$progon_was\" != \"$(printf '%s\\n' \"$progon_now\" | awk '{print $1 \" \" $2}')\" ]",
        "}",
    ])


class JvmAdapter(Adapter):
    name = "jvm"
    console_file = STREAM_FILE

    def validate_options(self, options, fail):
        allowed = {"build", "wrapper", "tasks", "goals", "args"}
        for key in options:
            if key not in allowed:
                fail(key, "unknown option (known: %s)" % ", ".join(sorted(allowed)))
        result = {"build": options.get("build"), "wrapper": options.get("wrapper", "auto"), "tasks": ["test"],
                  "goals": ["test"], "args": []}
        if result["build"] is not None and result["build"] not in BUILDS:
            fail("build", "must be one of %s (or left out: found from the project's files)" % ", ".join(BUILDS))
        if result["wrapper"] not in ("auto", True, False):
            fail("wrapper", "must be \"auto\" (the project's gradlew/mvnw when it has one), true or false")
        for key in ("tasks", "goals", "args"):
            if key in options:
                value = options[key]
                if not isinstance(value, list) or not all(isinstance(a, str) and a for a in value) or (
                        key != "args" and not value):
                    fail(key, "must be a list of %s" % {"tasks": "Gradle tasks", "goals": "Maven goals and phases",
                                                        "args": "arguments of the build tool"}[key])
                result[key] = list(value)
        return result

    def validate_selection(self, selection, fail):
        for key in selection:
            if key != "allow":
                fail(key, "unknown key (known: allow)")
        allow = selection.get("allow", DEFAULT_ALLOW)
        if not isinstance(allow, list) or not all(a in ("tests", "modules") for a in allow):
            fail("allow", "must be a list of: tests, modules")
        return {"allow": list(allow)}

    def _build(self, profile):
        if profile.options["build"]:
            return profile.options["build"]
        from ..snapshot import snapshot_files
        prefix = "" if profile.workdir == "." else profile.workdir.strip("/") + "/"
        found = _detect(set(snapshot_files(profile.sources)), prefix)
        if found is None:
            raise UsageError("jvm: cannot tell the build of %s (a settings.gradle(.kts)/build.gradle(.kts) or a "
                             "pom.xml, not both): set options.build = \"gradle\" or \"maven\"" % profile.workdir)
        return found

    def parse_narrowing(self, args, profile):
        """Gradle: task paths (`:module:test`, in place of the profile's tasks) and `--tests PATTERN`s (or bare
        patterns; `Class#method` is taken as `Class.method`). Patterns narrow the task paths written right before
        them (`:a:test :b:test --tests P` narrows both; `:a:test --tests P :b:test --tests Q` each its own), and
        patterns before the first task path every task of the run; progon writes each task's patterns after it, as
        Gradle applies an option to the task before it. Maven: `-Dtest=PATTERNS` (or a bare pattern) selects
        Surefire's tests and no integration test, `-Dit.test=PATTERNS` Failsafe's and no unit test, both select
        both; `-pl MODULES` (with `-am` when given)."""
        build = self._build(profile)
        allow = profile.selection["allow"]
        if build == "gradle":
            return self._gradle_narrowing(args, allow)
        tests, it_tests, modules, also_make = [], [], [], False
        index = 0
        while index < len(args):
            token = args[index]
            name, value = split_flag(token)
            if name in ("-pl", "--projects"):
                check_allowed("modules", allow, "jvm")
                if value is None:
                    index += 1
                    value = args[index] if index < len(args) else None
                modules += _items(name, value)
            elif token.startswith("-Dtest="):
                check_allowed("tests", allow, "jvm")
                tests += _items("-Dtest", token[len("-Dtest="):])
            elif token.startswith("-Dit.test="):
                check_allowed("tests", allow, "jvm")
                it_tests += _items("-Dit.test", token[len("-Dit.test="):])
            elif token in ("-am", "--also-make"):
                check_allowed("modules", allow, "jvm")
                also_make = True
            elif token.startswith("-"):
                raise UsageError("jvm: unknown narrowing argument %s for maven (tests: -Dtest=PATTERNS, integration "
                                 "tests: -Dit.test=PATTERNS; modules: -pl MODULES [-am])" % token)
            else:
                check_allowed("tests", allow, "jvm")
                tests += _items("a test pattern", token)
            index += 1
        if also_make and not modules:
            raise UsageError("jvm: -am adds the modules the selected ones need: give the modules with -pl")
        return {"build": build, "tests": tests, "it_tests": it_tests, "modules": modules, "also_make": also_make}

    def _gradle_narrowing(self, args, allow):
        leading, tasks, group = [], [], []
        index = 0
        while index < len(args):
            token = args[index]
            name, value = split_flag(token)
            if name == "--tests":
                check_allowed("tests", allow, "jvm")
                if value is None:
                    index += 1
                    value = args[index] if index < len(args) else None
                if not value:
                    raise UsageError("jvm: --tests needs a test pattern")
                self._narrow(leading, group, value)
            elif token.startswith(":"):
                check_allowed("modules", allow, "jvm")
                if token == ":":
                    raise UsageError("jvm: %r is no task path (:module:task)" % token)
                if group and group[-1][1]:
                    group = []  # a task after patterns starts the next group
                tasks.append([token, []])
                group.append(tasks[-1])
            elif token.startswith("-"):
                raise UsageError("jvm: unknown narrowing argument %s for gradle (tests: --tests PATTERN; tasks: "
                                 ":module:task)" % token)
            else:
                check_allowed("tests", allow, "jvm")
                if not token:
                    raise UsageError("jvm: an empty test pattern")
                self._narrow(leading, group, token.replace("#", "."))
            index += 1
        return {"build": "gradle", "tests": leading, "tasks": tasks}

    @staticmethod
    def _narrow(leading, group, pattern):
        for task in group or [[None, leading]]:
            task[1].append(pattern)

    def describe_selection(self, selection):
        if selection["build"] == "gradle":
            parts = [p for t in selection["tests"] for p in ("--tests", t)]
            for task, patterns in selection["tasks"]:
                parts += [task] + [p for t in patterns for p in ("--tests", t)]
        else:
            parts = (["-Dtest=" + ",".join(selection["tests"])] if selection["tests"] else []) + (
                ["-Dit.test=" + ",".join(selection["it_tests"])] if selection.get("it_tests") else []) + (
                ["-pl", ",".join(selection["modules"])] if selection["modules"] else []) + (
                ["-am"] if selection["also_make"] else [])
        return " ".join(parts)

    def snapshot_extras(self, profile, selection, src):
        """Notes in the selection the snapshot's JVM sources under a source root (`sources`: their paths from the
        workdir; `source_prefix`: the workdir's path from the repository root), so that a failure is placed in its own
        module's file."""
        prefix = "" if profile.workdir == "." else profile.workdir.strip("/") + "/"
        base = Path(src) / prefix
        sources = []
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in ("build", "target", "node_modules"))
            for name in sorted(files):
                if not name.endswith(SOURCE_EXTENSIONS):
                    continue
                path = (Path(root) / name).relative_to(base).as_posix()
                if SOURCE_ROOT_RE.search(path):
                    sources.append(path)
                    if len(sources) >= MAX_SOURCES:
                        break
            if len(sources) >= MAX_SOURCES:
                break
        selection["sources"] = sources
        selection["source_prefix"] = prefix
        if selection.get("build") == "maven":
            # Maven's own flags that hide its console (Gradle's --quiet keeps the listener's lines: it is Gradle's)
            options = getattr(profile, "options", None) or {}
            quiet = _maven_quiet(list(options.get("args") or []) + list(options.get("goals") or []))
            if quiet:
                raise UsageError("jvm: %s in the profile's args or goals hides the console progon checks the reports "
                                 "against (each class Surefire and Failsafe ran); leave it out" % quiet)
            config = base / ".mvn" / "maven.config"
            if config.is_file():
                # one or more arguments per line; a line starting with # is a comment (Maven 3.9.3 and later)
                words = [w for line in config.read_text(errors="replace").splitlines()
                         if not line.strip().startswith("#") for w in line.split()]
                quiet = _maven_quiet(words)
                if quiet:
                    raise UsageError("jvm: .mvn/maven.config has %s, which hides the console progon checks the "
                                     "reports against (each class Surefire and Failsafe ran)" % quiet)
            selection["maven_modules"] = _maven_modules(base)
        return {}

    def environment(self, profile, ctx):
        # MAVEN_ARGS (Maven 3.9 and later): the local repository of every mvn of the run, a prepare step's too
        return {"GRADLE_USER_HOME": ctx.scratch_dir + "/gradle-home", "MAVEN_USER_HOME": ctx.scratch_dir + "/maven-home",
                "MAVEN_ARGS": "-Dmaven.repo.local=%s/maven-repository" % ctx.scratch_dir}

    # each JVM the Gradle build's JAVA_TOOL_OPTIONS reaches notes it on stderr (GRADLE_IPV6)
    tail_noise = ("Picked up JAVA_TOOL_OPTIONS:",)

    def ipv6_options(self, profile, ctx):
        # A JVM connects over IPv4 first whatever the network offers, unless told otherwise, so the JVM that downloads
        # is told: Maven's own, for every mvn of the run. Gradle's is in its test fragment (GRADLE_IPV6).
        return {} if self._build(profile) == "gradle" else {"MAVEN_OPTS": IPV6_JVM_OPTION}

    def test_fragment(self, profile, selection, ctx):
        options = profile.options
        build = selection["build"]
        report = ctx.report_dir
        wrapper, tool = WRAPPERS[build]
        env = ""
        if build == "gradle":
            init = "%s/%s" % (report, INIT_SCRIPT)
            argv = ["--no-daemon", "--console=plain", "--continue", "--init-script", init] + options["args"]
            tasks = selection["tasks"] or [[task, []] for task in options["tasks"]]
            for task, own in tasks:
                patterns = selection["tests"] + own
                argv += [task] + [p for t in patterns for p in ("--tests", t)]
            env = "PROGON_TASKS_FILE=%s PROGON_PROJECTS_FILE=%s " % (quote(["%s/%s" % (report, TASKS_FILE)]),
                                                                    quote(["%s/%s" % (report, PROJECTS_FILE)]))
            setup = ["cat > \"%s\" <<'PROGON_GRADLE_EOF'" % init, resource_text(INIT_SCRIPT).rstrip("\n"),
                     "PROGON_GRADLE_EOF", GRADLE_IPV6]
        else:
            # A failed test does not stop the build (its later phases, Failsafe, the other modules): the verdict comes
            # from the reports, and the failures Maven then only logs (a fork's timeout, too many flaky tests) from
            # its console.
            argv = ["-B", "-fae", "-Dmaven.repo.local=%s/maven-repository" % ctx.scratch_dir,
                    "-Dmaven.test.failure.ignore=true"] + options["args"]
            # a selection of one kind of tests selects none of the other: Surefire's -Dtest would run a matching
            # integration test too, so each plugin gets its own patterns, or none of its tests. Only the plugin
            # progon narrowed may match nothing; the project's own selections keep its policy.
            if selection["tests"] or selection.get("it_tests"):
                argv.append("-Dsurefire.failIfNoSpecifiedTests=false")
            if selection.get("it_tests"):
                argv += ["-Dfailsafe.failIfNoSpecifiedTests=false", "-Dit.failIfNoSpecifiedTests=false"]
            if selection["tests"]:
                argv.append("-Dtest=" + ",".join(selection["tests"]))
            elif selection.get("it_tests"):
                argv.append("-Dtest=" + NO_TEST)
            if selection.get("it_tests"):
                argv.append("-Dit.test=" + ",".join(selection["it_tests"]))
            elif selection["tests"]:
                argv.append("-DskipITs=true")
            if selection["modules"]:
                argv += ["-pl", ",".join(selection["modules"])] + (["-am"] if selection["also_make"] else [])
            argv += options["goals"]
            setup = []
        # the wrapper runs through sh: a checkout may lose its executable bit (core.filemode, a Windows commit)
        if options["wrapper"] is True:
            choose = "progon_build=%s; progon_sh=sh" % wrapper
        elif options["wrapper"] is False:
            choose = "progon_build=%s; progon_sh=" % tool
        else:  # the project's wrapper when it has one
            choose = ("if [ -f %s ]; then progon_build=%s; progon_sh=sh; else progon_build=%s; progon_sh=; fi"
                      % (wrapper, wrapper, tool))
        failed = '"%s/%s"' % (report, PREPARE_FAILED)
        return "\n".join(['mkdir -p "%s"' % report, ": > %s" % failed] + setup + [
            # the reports of earlier runs in the default places go (a Gradle test task whose outputs are gone runs
            # again); every other one is listed with its cksum, to be told from what the run writes
            "%s 2>/dev/null || printf 'cannot remove the reports of an earlier run\\n' >> %s"
            % (junit.find_clear_fragment(STALE_REPORTS), failed),
            ': > "%s/%s"' % (report, START_MARK),
            "find . -type f %s -exec cksum {} + > \"%s/%s\" 2>/dev/null || printf 'cannot list the reports in the tree\\n'"
            " >> %s" % (" ".join(_report_files()), report, BEFORE, failed),
            _keep_function(report),
            choose,
            "{ printf 'progon: build tool %%s\\n' \"$progon_build\"; %s$progon_sh \"$progon_build\" %s 2>&1; printf '%%s\\n' \"$?\" > "
            "\"%s\"; } | progon_progress > \"%s/%s\""
            % (env, quote(argv), ctx.exit_file, report, STREAM_FILE),
        ] + junit.find_copy_fragment(_report_files(), report, keep='progon_jvm_keep "$j"'))

    def stop_fragment(self, profile, selection, ctx):
        """The reports the build wrote before the stop, found and copied as at the end of the fragment; only once the
        build had begun (its stream file is there), so the list of the earlier reports is whole."""
        report = ctx.report_dir
        # into a directory of its own, marked done at its end (junit.STOP_DIR): a copy the bound cuts short takes
        # nothing away from what the end of the build had copied
        stopped = "%s/%s" % (report, junit.STOP_DIR)
        return (["if [ -f %s ]; then" % quote(["%s/%s" % (report, STREAM_FILE)]), "  " + _keep_function(report)]
                + ["  " + line for line in junit.find_copy_fragment(_report_files(), stopped,
                                                                    keep='progon_jvm_keep "$j"')]
                + ["  : > %s" % quote(["%s/%s" % (stopped, junit.STOP_DONE)]), "fi"])

    def progress_awk(self):
        return resource_text(PROGRESS_AWK)

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        failed = report_dir / PREPARE_FAILED
        problems = [l for l in failed.read_text(errors="replace").splitlines() if l] if failed.is_file() else []
        if problems:
            raise ValueError("before the build: %s" % "; ".join(problems))
        build = selection["build"]
        tasks = _read_tasks(report_dir / TASKS_FILE) if build == "gradle" else []
        sources = Sources(selection.get("sources") or [], selection.get("source_prefix", ""), tasks)

        def kwargs_for(path):
            return {"locate": sources.locate(sources.module_of(path))}

        per_file, _ = junit.parse_copied(report_dir, kwargs_for=kwargs_for, by_file=True, suite_from="classname")
        stream = report_dir / STREAM_FILE
        console = read_console(stream)
        stages = []
        if build == "gradle":
            files = [(path, sources.task_of(path), cases) for path, cases in per_file]
            tests = [t for path, task, cases in files for t in gradle_attempts(cases, console.executions(task))]
            narrowing = bool(selection.get("tests") or any(own for _, own in selection.get("tasks", [])))
            stages += gradle_completeness(files, console, tasks, narrowing)
        else:
            tests = [t for _, cases in per_file for t in cases]
            stages += maven_completeness(tests, console, [(sources.module_of(path), cases) for path, cases in per_file],
                                         selection.get("maven_modules"))
        if build == "gradle":
            # a failed task's module is its project's own directory (a projectDir of its own), where Gradle said it
            projects = _read_projects(report_dir / PROJECTS_FILE)
            for kind, step, _ in console.steps:
                if kind == "gradle" and step:
                    project = step["name"].rsplit(":", 1)[0] or ":"
                    if project in projects:
                        step["module"] = projects[project]
        tests += console.builds
        stages += console.stages(any(t["status"] == model.FAILED for t in tests if model.is_counted(t)),
                                 selection.get("maven_modules"))
        return tests, ([model.new_stage("test", "fail", "; ".join(stages)[:STAGE_REASON_MAX], stream)]
                       if stages else []), None


def _maven_quiet(words):
    return next((w for w in words if w in MAVEN_QUIET or w.startswith(("--log-file=", "-l="))), None)


def _items(name, value):
    """The comma-separated values of a narrowing argument; an empty one is refused (it would select every test)."""
    items = (value or "").split(",")
    if not value or not all(items):
        raise UsageError("jvm: %s needs a value with no empty item (got %r)" % (name, value or ""))
    return items


def _maven_modules(base):
    """{artifactId: the module's directory from the workdir ("" for the root)} of the snapshot's pom.xml files: the
    console names a module by its artifactId, the reports lie in its directory."""
    modules = {}
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in ("build", "target", "node_modules", "src"))
        if "pom.xml" not in files:
            continue
        try:
            project = ET.parse(Path(root) / "pom.xml").getroot()
        except (ET.ParseError, OSError):
            continue
        artifact = next((child.text for child in project if child.tag.rsplit("}", 1)[-1] == "artifactId"), None)
        if artifact:
            modules.setdefault(artifact.strip(), Path(root).relative_to(base).as_posix().strip(".").strip("/"))
    return modules


def _read_projects(path):
    """{Gradle project path: its directory from the root project's ("." for the root)} the init script wrote."""
    projects = {}
    if Path(path).is_file():
        for line in Path(path).read_text(errors="replace").splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and parts[0].startswith(":"):
                projects[parts[0]] = parts[1] or "."
    return projects


def _read_tasks(path):
    """[(task path, project directory, narrowed, JUnit XML directory or "")] of the Gradle test tasks that ran (the
    init script's lines; the directories from the root project's)."""
    tasks = []
    if Path(path).is_file():
        for row in Path(path).read_text(errors="replace").splitlines():
            parts = row.split("\t")
            if len(parts) in (3, 4):
                xml = parts[3].strip("/") if len(parts) == 4 else ""
                tasks.append((parts[0], "" if parts[1] in ("", ".") else parts[1].strip("/"), parts[2] == "1",
                              "" if xml in ("", ".") else xml))
    return tasks


def _relative(report_path):
    return report_path[2:] if report_path.startswith("./") else report_path


class Sources:
    """The snapshot's JVM sources and the build's test tasks: which module wrote a report, which Gradle task, and the
    file a stack frame names."""

    def __init__(self, paths, prefix, tasks=()):
        self.prefix = prefix
        self.owned = {}      # module ("" for the root project) -> its source paths
        for path in paths:
            match = SOURCE_ROOT_RE.search(path)
            if match:
                module = path[:match.start()].strip("/")
                self.owned.setdefault(module, []).append((path, path[match.end():]))
        self.tasks = list(tasks)

    def task_of(self, report_path):
        """The Gradle test task that wrote a report: the one whose JUnit XML directory holds it (the innermost); else,
        without such a directory, the one of the innermost project directory that holds it under its build/ (the
        root project's `build/` only, never the whole tree), by the task's name in the path when the project ran
        several; None when unknown."""
        path = _relative(report_path)
        found = [(len(xml), task) for task, _, _, xml in self.tasks if xml and path.startswith(xml + "/")]
        if found:
            longest = max(length for length, _ in found)
            owners = sorted({task for length, task in found if length == longest})
            # a directory several tasks write into: the report may be either's, so it is no one's (its failures keep
            # their stack's place, and the tasks' listener lines find it missing)
            return owners[0] if len(owners) == 1 else None
        best = None
        for task, directory, _, _ in self.tasks:
            head = directory + "/" if directory else ""
            if path.startswith(head + "build/"):
                if best is None or len(directory) > len(best[0]):
                    best = (directory, [])
                if len(directory) == len(best[0]):
                    best[1].append(task)
        if best is None:
            return None
        if len(best[1]) == 1:
            return best[1][0]
        named = [t for t in best[1] if "/%s/" % t.rsplit(":", 1)[-1] in "/" + path]
        return named[0] if len(named) == 1 else None

    def module_of(self, report_path):
        """The module that wrote a report: the project of its Gradle task; else the module whose build directory holds
        it (`<module>/build/` or `<module>/target/`, the root project's `build/` or `target/`); None when unknown (a
        directory of the project's own choosing): then no module's file is taken for its failures."""
        task = self.task_of(report_path)
        if task is not None:
            return next(directory for path, directory, _, _ in self.tasks if path == task)
        path = _relative(report_path)
        for module in sorted(self.owned, key=len, reverse=True):
            head = module + "/" if module else ""
            if path.startswith(head + "build/") or path.startswith(head + "target/"):
                return module
        return None

    def locate(self, module):
        """A `locate` hook: the frame of the test's class (`junit.java_frame`), as the path from the repository root
        of the file it names in the report's own module (by its package path, else by its file name, when one file
        has it); else the frame's package path as it is (never another module's file, nor a guess when the module is
        unknown)."""
        frame = junit.java_frame()

        def locate(failure):
            found = frame(failure)
            if not found:
                return None
            relative, line = found
            if module is None:
                return relative, line
            owned = self.owned.get(module, [])
            for test in (lambda tail: tail == relative,
                         lambda tail: posixpath.basename(tail) == posixpath.basename(relative)):
                hits = [path for path, tail in owned if test(tail)]
                if len(hits) == 1:
                    return self.prefix + hits[0], line
                if hits:
                    break
            return relative, line
        return locate


def gradle_attempts(cases, executions):
    """The tests of one Gradle report file: its cases (every execution of a test a case of its own) in their order,
    told apart by the listener's executions of that class in that task in the same order — each one's round (a test
    executor: a retry runs in a new one) and Gradle's own name of the test (a method and its index: unique in a
    round, where two dynamic tests may share a display name). The executions of one name in different rounds are the
    attempts of one test: passed after a failed attempt it is a pass, `flaky`; failed and not passed after (failed
    again, or skipped on its retry), a failure; each with its attempts. When the cases and the executions do not line up (a report the project merged itself, a
    listener line missing), every case stays a result of its own."""
    by_class = {}
    for case in cases:
        by_class.setdefault(case["suite"][0], []).append(case)
    result = []
    for name, group in by_class.items():
        runs = executions.get(name, [])
        if len(runs) != len(group) or any(LISTENER_STATUS[status] != case["status"]
                                           for (status, _, _), case in zip(runs, group)):
            result += group
            continue
        attempts = {}
        for (_, round_, test), case in zip(runs, group):
            seen = attempts.setdefault(test, {})
            if round_ in seen:  # two executions of one name in one round: no attempts of one test
                attempts = None
                break
            seen[round_] = case
        if attempts is None:
            result += group
            continue
        for tries in attempts.values():
            ordered = list(tries.values())
            last = ordered[-1]
            if len(ordered) == 1:
                result.append(last)
                continue
            extra = dict(last.get("extra") or {}, attempts=len(ordered))
            statuses = {c["status"] for c in ordered}
            if last["status"] == model.PASSED and model.FAILED in statuses:
                extra["flaky"] = True
                result.append(dict(last, rawStatus="flaky", extra=extra))
            elif model.FAILED in statuses and last["status"] != model.FAILED:
                # a failure only a pass takes back: a retry skipped (an assumption) leaves the failure, its place
                failed = [c for c in ordered if c["status"] == model.FAILED][-1]
                result.append(dict(failed, extra=dict(failed.get("extra") or {}, attempts=len(ordered))))
            else:
                result.append(dict(last, extra=extra))
    return result


def gradle_completeness(files, console, tasks, narrowing):
    """The failed steps that a Gradle run's reports do not answer for: tests the listener saw run with fewer cases in
    the reports than executions (a report disabled, or written outside the tree), and a narrowed run (`narrowing`)
    whose narrowed tasks ran no test, or did not run, while another test task did (one the build ran because a
    narrowed one depends on it): its results do not answer the selection."""
    problems = []
    cases = {}
    for _, task, file_cases in files:
        for case in file_cases:
            cases.setdefault((task, case["suite"][0]), []).append(case)
    missing, merged = {}, {}
    for (task, name), runs in console.gradle.items():
        found = cases.get((task, name), [])
        # skipped cases beyond the skipped executions the listener saw are containers Gradle skipped as a whole (a
        # disabled or aborted parameterized method, JUnit Pioneer's @CartesianTest): written in the report, never run.
        # Counted, not named: a case's name may be its display name, the listener's is the method's.
        containers = max(0, sum(1 for c in found if c["status"] == model.SKIPPED)
                         - sum(1 for status, _, _ in runs if status == "SKIPPED"))
        if len(found) - containers == len(runs):
            continue
        if not _merged_attempts(found, runs):
            (merged if any((c.get("extra") or {}).get("attempts") for c in found) else missing).setdefault(
                task, []).append(name)
    for task, names in sorted(missing.items()):
        problems.append("the JUnit reports of task %s hold fewer cases than the tests it ran (%s): a report disabled "
                        "or written outside the project" % (task, ", ".join(sorted(names)[:5])))
    for task, names in sorted(merged.items()):
        problems.append("the JUnit reports of task %s merge executions that are not attempts of one test (%s): the "
                        "project's reports.junitXml.mergeReruns merges by display name" % (task, ", ".join(sorted(names)[:5])))
    narrowed = {task for task, _, flag, _ in tasks if flag}
    if narrowing:
        ran = lambda wanted: [task for (task, _), runs in console.gradle.items() if wanted(task)
                              and any(status != "SKIPPED" for status, _, _ in runs)]
        others = sorted(set(ran(lambda task: task not in narrowed)))
        if others and not ran(lambda task: task in narrowed):
            problems.append("the narrowed task(s) %s ran no test; the tests that ran are of %s, which the selection "
                            "did not narrow (the build runs it for a narrowed task)" % (
                                ", ".join(sorted(narrowed)) or "(none ran)", ", ".join(others)))
    return problems


def _merged_attempts(cases, runs):
    """Whether the cases of a report Gradle merged (the project's mergeReruns: a case per display name with its
    attempts) answer for the listener's executions one by one: each case's attempts are the next executions, of one
    test (one name), each in its own round, with the case's outcome as the last one's."""
    index = 0
    for case in cases:
        count = (case.get("extra") or {}).get("attempts") or 1
        taken = runs[index:index + count]
        index += count
        if len(taken) != count or len({test for _, _, test in taken}) != 1 or len({r for _, r, _ in taken}) != count:
            return False
        last = LISTENER_STATUS[taken[-1][0]]
        if last != case["status"] and not (case["status"] == model.PASSED and last == model.PASSED):
            return False
    return index == len(runs)


def maven_completeness(tests, console, files=None, modules=None):
    """The failed steps that a Maven run's reports do not answer for: a test class Surefire or Failsafe summed up with
    no case in the reports of its own module (by the module's directory, `modules`: artifactId -> directory; a report
    outside every module's target/ may be any module's), a module whose reports hold fewer cases than the tests its
    executions ran, and fewer cases or failures in all the reports than the plugins' totals ("Tests run: N,
    Failures: F, Errors: E") of all their executions (a report disabled, overwritten by another execution, or written
    outside the tree)."""
    problems = []
    if not console.maven_end and not console.maven_fatal:
        problems.append("Maven's console does not show the end of its build (\"Total time\"): its log was quieted "
                        "or sent elsewhere (a log level or log file in .mvn/jvm.config, MAVEN_OPTS or the profile), "
                        "or the build was cut short; progon cannot tell that every execution reported")
    modules = modules or {}
    files = files if files is not None else [(None, tests)]
    by_dir = {}
    for directory, cases in files:
        by_dir.setdefault(directory, []).extend(cases)

    def reported(module):
        directory = modules.get(module)
        if directory is None:
            return [c for cases in by_dir.values() for c in cases]  # its directory unknown: any report
        return by_dir.get(directory, []) + by_dir.get(None, [])

    def holds(name, cases):
        # the class itself, a nested class of it, or a report name with a suffix (reportNameSuffix)
        return any(c["suite"][0] == name or (c["suite"][0].startswith(name) and not re.match(
            r"[\w.]", c["suite"][0][len(name)])) for c in cases)
    absent = sorted({"%s (%s)" % (name, module) for module, name, _, _ in console.maven_classes
                     if not holds(name, reported(module))})
    if absent:
        problems.append("Maven ran test class(es) with no JUnit report of their module: %s" % ", ".join(absent[:5]))
    ran_by_module = {}
    for module, _, ran, _ in console.maven_classes:
        ran_by_module[module] = ran_by_module.get(module, 0) + ran
    for module, ran in sorted(ran_by_module.items()):
        directory = modules.get(module)
        if directory is not None and None not in by_dir:
            held = sum(1 for c in by_dir.get(directory, []) if c["name"] != "(build)")
            if held < ran:
                problems.append("the JUnit reports of module %s hold %d test(s), its executions ran %d: a report "
                                "disabled or overwritten" % (module, held, ran))
    ran, failed = console.maven_totals
    cases = sum(1 for t in tests if t["name"] != "(build)")
    failures = sum(1 for t in tests if t["status"] == model.FAILED and t["name"] != "(build)")
    if ran > cases or failed > failures:
        problems.append("the JUnit reports hold %d test(s) and %d failure(s), Maven reported %d and %d: a report "
                        "disabled, overwritten or written outside the project" % (cases, failures, ran, failed))
    return problems


class Console:
    """What the build's console says, read line by line (`read_console`)."""

    def __init__(self):
        self.builds = []          # (build) failures
        self.steps = []           # (kind, step, reason): a failed task or goal, or what Maven only logged
        self.gradle = {}          # (task, class) -> [(status, round, name)] of the listener's lines, in order
        self.maven_classes = []   # (module, class, tests run, failures and errors) of each class's first summary in
        #                           its execution
        self.maven_totals = (0, 0)  # tests run and failures + errors of the plugins' "Results:" totals
        self.maven_end = False    # Maven's "[INFO] Total time:": its console was not quieted or sent elsewhere
        self.maven_fatal = False  # an error that stopped Maven ("... -> [Help 1]"): the build failed, visibly

    def executions(self, task):
        return {name: runs for (t, name), runs in self.gradle.items() if t == task}

    def stages(self, has_failures, modules=None):
        """The reasons of the failed steps no result explains: a test task's failing tests (the listener saw a test of
        that task fail; a Maven module whose classes had failures), a compilation whose own module has a (build)
        failure (a Gradle project's directory; a Maven artifactId's, `modules`); without a failed test, only what
        Maven merely logged (a nonzero exit of the build is a failed stage already, with its own reason)."""
        modules = modules or {}
        built = {t["suite"][0] for t in self.builds}
        failed_tasks = {task for (task, _), runs in self.gradle.items() if any(s == "FAILURE" for s, _, _ in runs)}
        failed_modules = {module for module, _, _, bad in self.maven_classes if bad}
        reasons = []
        for kind, step, reason in self.steps:
            if kind != "logged":
                if not has_failures:
                    continue
                if step and any(mark in reason for mark in TEST_FAILURE_MARKS) and (
                        step["name"] in failed_tasks if kind == "gradle" else step["module"] in failed_modules):
                    continue
                if step and COMPILE_STEP_RE.search(step["name"].rsplit(":", 1)[-1]) and (
                        (step["module"] if kind == "gradle" else modules.get(step["module"], "?") or ".") in built):
                    continue  # explained by the (build) failures of its own module
            text = "%s: %s" % (step["label"], reason) if step else reason
            if text not in reasons:
                reasons.append(text)
        return reasons


def _gradle_module(task):
    """The directory of a Gradle task's project, as the default layout has it (`:libs:deep:compileTestJava` ->
    `libs/deep`, a root task "."): the module its (build) failures name."""
    parts = task.strip(":").split(":")[:-1]
    return "/".join(parts) if parts else "."


def read_console(stream):
    """The build's console (`Console`), read line by line.

    A `(build)` failure per source file the compiler rejected: its first error's place, the error lines as the
    message; the suite is the file's module (the part of its path before `src/`). A failed step: each of Gradle's
    "What went wrong" (its task), each of Maven's "Failed to execute goal" (its goal and project, with the reason on
    the lines after it), each failure Surefire or Failsafe only logs as Maven ignores test failures (its plugin and
    module: a timeout of a fork, too many flaky tests). Gradle's listener lines and Maven's class summaries and totals,
    for telling a report that is missing.
    """
    console = Console()
    by_file, order = {}, []
    wrong = None
    goal = None  # a failed Maven goal whose reason is on the lines after it
    execution = None  # (plugin, module) of the Maven execution the lines are of
    execution_number = 0
    summed = set()
    results = False
    if not Path(stream).is_file():
        return console

    def compiler_error(text):
        for pattern in COMPILER_RES:
            match = pattern.match(text)
            if match:
                path = match.group(1)[len("/work/repo/"):]
                if path not in by_file:
                    by_file[path] = (int(match.group(2)), [])
                    order.append(path)
                lines = by_file[path][1]
                entry = "%s:%s: %s" % (path, match.group(2), match.group(3))
                if len(lines) < BUILD_MESSAGE_LINES and entry not in lines:  # Gradle repeats it
                    lines.append(entry)
                return

    def gradle_step(lines):
        task = GRADLE_TASK_RE.match(lines[0])
        step = {"name": task.group(1), "module": _gradle_module(task.group(1)),
                "label": "task %s" % task.group(1)} if task else None
        console.steps.append(("gradle", step, " ".join(lines)))

    def maven_step(text):
        found = MAVEN_GOAL_RE.match(text)
        step = None
        if found:
            plugin_goal = found.group(1)
            name = plugin_goal.rsplit(":", 1)[-1]
            step = {"name": name, "module": found.group(3), "label": "Maven goal %s on project %s" % (name, found.group(3))}
        console.steps.append(("maven", step, text))

    with open(stream, errors="replace") as handle:
        for raw in handle:
            line = raw.rstrip("\n")
            text = line.strip()
            listener = GRADLE_TEST_RE.match(line)
            if listener:
                status, task, round_, name, test = listener.groups()
                console.gradle.setdefault((task, name), []).append((status, round_, test))
                continue
            if wrong is not None:
                if text:
                    wrong.append(text)
                    continue
                gradle_step(wrong)
                wrong = None
            if goal is not None:
                detail = text[len("[ERROR]"):].strip() if text.startswith("[ERROR]") else None
                if detail is None or detail.startswith(("->", "Failed to execute goal ")):
                    maven_step(goal)
                    goal = None
                elif detail and not detail.startswith("See "):
                    # the reason, which may be a compiler's error line too (gmavenplus)
                    maven_step(goal + " " + detail)
                    goal = None
                    compiler_error(text)
                    continue
                else:
                    continue
            if text == "* What went wrong:":
                wrong = []
                continue
            found = MAVEN_EXECUTION_RE.match(text)
            if found:
                execution = (found.group(1), found.group(3))
                execution_number += 1
                results = False
                continue
            if text.startswith("[INFO] Total time:"):
                console.maven_end = True
                continue
            if text.startswith("[ERROR]") and MAVEN_HELP_RE.search(text):
                console.maven_fatal = True
            if text == "[INFO] Results:":
                results = True
                continue
            found = MAVEN_TOTAL_RE.match(text)
            if found and results:
                ran, failures, errors = int(found.group(1)), int(found.group(2)), int(found.group(3))
                console.maven_totals = (console.maven_totals[0] + ran, console.maven_totals[1] + failures + errors)
                results = False
                continue
            found = MAVEN_CLASS_RE.search(text)
            if found and execution:
                key = (execution_number, found.group(5))
                if key not in summed:  # the first summary of the class in its execution; a rerun's comes after
                    summed.add(key)
                    console.maven_classes.append((execution[1], found.group(5), int(found.group(1)),
                                                  int(found.group(2)) + int(found.group(3))))
                continue
            if text.startswith("[ERROR] Failed to execute goal "):
                head = text[len("[ERROR] "):]
                if head.endswith(":"):
                    goal = head
                else:
                    maven_step(head)
                continue
            logged = MAVEN_LOGGED_RE.match(text)
            if logged:
                step = {"name": "", "module": execution[1], "label": "%s on %s" % (
                    {"surefire": "Surefire", "failsafe": "Failsafe"}[execution[0]], execution[1])} if execution else None
                console.steps.append(("logged", step, logged.group(1)))
                continue
            compiler_error(text)
    if wrong:
        gradle_step(wrong)
    if goal is not None:
        maven_step(goal)
    for path in order:
        line, lines = by_file[path]
        module = path.split("/src/", 1)[0] if "/src/" in path else "."
        console.builds.append(model.new_test("(build)", model.FAILED, [module], message="\n".join(lines),
                                             filePath=path, line=line, rawStatus="build-failed"))
    return console
