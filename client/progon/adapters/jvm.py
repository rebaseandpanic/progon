"""JVM stack adapter: Gradle or Maven (Surefire) running tests on the JUnit Platform (JUnit 5/6, Kotest, Spock 2).

One adapter for both builds: their results are the same JUnit XML files (read by the shared JUnit layer, the suite of
a test its class), the same failure places (the frame of the test's class in its stack) and the same retries; the
build differs in its command, its narrowing, its live progress and where its caches go.

- Gradle: `<gradlew or gradle> --no-daemon --continue --init-script <progon's> <task [--tests P]...>`. The init
  script changes no file of the project: it merges a test's retries into its one JUnit case when the task retries,
  lets a task progon narrowed match no test, and prints one line per finished test for the live progress. The Gradle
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
from pathlib import Path

from .. import model
from ..errors import UsageError
from . import junit
from .base import Adapter, check_allowed, quote, resource_text, split_flag

STREAM_FILE = "stream.log"
BUILDS = ("gradle", "maven")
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
# What the builds say of a step that failed for its tests (explained by the failed tests) or for compilation
# (explained by the (build) failures).
TEST_FAILURE_MARKS = ("There were failing tests", "There are test failures")
GRADLE_TASK_RE = re.compile(r"^Execution failed for task '([^']+)'")
MAVEN_GOAL_RE = re.compile(r"^Failed to execute goal (\S+) \(([^)]*)\) on project ([^:\s]+):?")
COMPILE_STEP_RE = re.compile(r"(?:^|:)(?:test)?[cC]ompile\w*$")  # compileTestJava, testCompile, compileTests
# The failures Surefire and Failsafe only log when Maven ignores test failures.
MAVEN_LOGGED_RE = re.compile(r"^(?:\[ERROR\] )?(There was a timeout in the fork|There (?:is|are) \d+ flakes? and "
                             r"failOnFlakeCount is set to \d+\.)")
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
    read is listed in junit-failed.txt: the collection then fails rather than miss a report."""
    before = "%s/%s" % (report, BEFORE)
    return "\n".join([
        "progon_jvm_keep() {",
        "  grep -q '<testsuite' \"$1\"; progon_rc=$?",
        '  if [ "$progon_rc" -gt 1 ]; then printf \'unreadable: %%s\\n\' "$1" >> "%s/junit-failed.txt"; return 1; fi'
        % report,
        '  [ "$progon_rc" -eq 0 ] || return 1',
        '  [ "$1" -nt "%s/%s" ] && return 0' % (report, START_MARK),
        "  progon_was=$(awk -v p=\"$1\" '{c = $1 \" \" $2; $1 = \"\"; $2 = \"\"; sub(/^  /, \"\"); if ($0 == p) { print c; exit }}' "
        '"%s")' % before,
        '  [ -z "$progon_was" ] && return 0',
        "  [ \"$progon_was\" != \"$(cksum < \"$1\" | awk '{print $1 \" \" $2}')\" ]",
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
        return {}

    def environment(self, profile, ctx):
        # MAVEN_ARGS (Maven 3.9 and later): the local repository of every mvn of the run, a prepare step's too
        return {"GRADLE_USER_HOME": ctx.scratch_dir + "/gradle-home", "MAVEN_USER_HOME": ctx.scratch_dir + "/maven-home",
                "MAVEN_ARGS": "-Dmaven.repo.local=%s/maven-repository" % ctx.scratch_dir}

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
            env = "PROGON_TASKS_FILE=%s " % quote(["%s/%s" % (report, TASKS_FILE)])
            setup = ["cat > \"%s\" <<'PROGON_GRADLE_EOF'" % init, resource_text(INIT_SCRIPT).rstrip("\n"),
                     "PROGON_GRADLE_EOF"]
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
            stages += maven_completeness(tests, console)
        tests += console.builds
        stages += console.stages(any(t["status"] == model.FAILED for t in tests if model.is_counted(t)))
        return tests, [model.new_stage("test", "fail", reason[:STAGE_REASON_MAX], stream) for reason in stages], None


def _items(name, value):
    """The comma-separated values of a narrowing argument; an empty one is refused (it would select every test)."""
    items = (value or "").split(",")
    if not value or not all(items):
        raise UsageError("jvm: %s needs a value with no empty item (got %r)" % (name, value or ""))
    return items


def _read_tasks(path):
    """[(task path, project directory, narrowed)] of the Gradle test tasks that ran (the init script's lines)."""
    tasks = []
    if Path(path).is_file():
        for row in Path(path).read_text(errors="replace").splitlines():
            parts = row.split("\t")
            if len(parts) == 3:
                tasks.append((parts[0], "" if parts[1] in ("", ".") else parts[1].strip("/"), parts[2] == "1"))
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
        """The Gradle test task that wrote a report: the one of the innermost project directory holding it, by the
        task's name in the path (`build/test-results/<name>/`) when the project ran several; None when unknown."""
        path = _relative(report_path)
        best = None
        for task, directory, _ in self.tasks:
            if directory == "" or path.startswith(directory + "/"):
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
            return next(directory for path, directory, _ in self.tasks if path == task)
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
    attempts of one test: passed after a failed attempt it is a pass, `flaky`; failed on its last one, a failure; each
    with its attempts. When the cases and the executions do not line up (a report the project merged itself, a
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
            key = (task, case["suite"][0])
            cases[key] = cases.get(key, 0) + 1
    merged = {(task, case["suite"][0]) for _, task, file_cases in files for case in file_cases
              if (case.get("extra") or {}).get("attempts")}
    missing = {}
    for (task, name), runs in console.gradle.items():
        found = cases.get((task, name), 0)
        if found < len(runs) and not ((task, name) in merged and found):
            missing.setdefault(task, []).append(name)
    for task, names in sorted(missing.items()):
        problems.append("the JUnit reports of task %s hold fewer cases than the tests it ran (%s): a report disabled "
                        "or written outside the project" % (task, ", ".join(sorted(names)[:5])))
    narrowed = {task for task, _, flag in tasks if flag}
    if narrowing:
        ran = lambda wanted: [task for (task, _), runs in console.gradle.items() if wanted(task)
                              and any(status != "SKIPPED" for status, _, _ in runs)]
        others = sorted(set(ran(lambda task: task not in narrowed)))
        if others and not ran(lambda task: task in narrowed):
            problems.append("the narrowed task(s) %s ran no test; the tests that ran are of %s, which the selection "
                            "did not narrow (the build runs it for a narrowed task)" % (
                                ", ".join(sorted(narrowed)) or "(none ran)", ", ".join(others)))
    return problems


def maven_completeness(tests, console):
    """The failed steps that a Maven run's reports do not answer for: a test class Surefire or Failsafe summed up with
    no case in the reports, and fewer cases or failures in the reports than the plugins' totals ("Tests run: N,
    Failures: F, Errors: E") of all their executions (a report disabled, overwritten by another execution, or written
    outside the tree)."""
    problems = []
    suites = {t["suite"][0] for t in tests}
    absent = sorted({name for _, name in console.maven_classes
                     if not any(s == name or s.startswith(name + "$") for s in suites)})
    if absent:
        problems.append("Maven ran test class(es) with no JUnit report: %s" % ", ".join(absent[:5]))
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
        self.maven_classes = []   # (module, class) of each class summary
        self.maven_totals = (0, 0)  # tests run and failures + errors of the plugins' "Results:" totals

    def executions(self, task):
        return {name: runs for (t, name), runs in self.gradle.items() if t == task}

    def stages(self, has_failures):
        """The reasons of the failed steps no result explains: a test task's failing tests (when a test failed) and
        a compilation whose module has a (build) failure; without a failed test, only what Maven merely logged (a
        nonzero exit of the build is a failed stage already, with its own reason)."""
        built = {t["suite"][0] for t in self.builds}
        reasons = []
        for kind, step, reason in self.steps:
            if kind != "logged":
                if not has_failures:
                    continue
                if any(mark in reason for mark in TEST_FAILURE_MARKS):
                    continue
                if step and COMPILE_STEP_RE.search(step["name"]) and (
                        step["module"] in built or step["module"] in {b.rsplit("/", 1)[-1] for b in built}):
                    continue  # explained by the (build) failures of its own module (Maven names its artifactId)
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
                results = False
                continue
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
                console.maven_classes.append((execution[1], found.group(5)))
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
