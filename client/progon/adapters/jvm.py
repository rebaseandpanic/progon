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
BEFORE = "jvm-before.txt"  # the reports in the tree before the build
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
# A compiling step: a Gradle compile task (compileTestJava, compileTestKotlin, compileTestGroovy), a Maven compile
# goal (the compiler's testCompile, gmavenplus' compileTests).
COMPILATION_RE = re.compile(r"Execution failed for task '[^']*:compile\w*'|Failed to execute goal \S+:(?:test)?"
                            r"[cC]ompile\w* ")
# The failures Surefire and Failsafe only log when Maven ignores test failures.
MAVEN_LOGGED_RE = re.compile(r"^(?:\[ERROR\] )?(There was a timeout in the fork|There (?:is|are) \d+ flakes? and "
                             r"failOnFlakeCount is set to \d+\.)")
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
    """The `find` arguments of the JUnit files of a build: `TEST-*.xml` holding a `<testsuite` (not a resource file
    of that name). The `-exec` test takes away find's own `-print`, hence the explicit one."""
    return ["-name", "'TEST-*.xml'", "-exec", "grep", "-q", "'<testsuite'", "{}", "\\;", "-print"]


def _written(report):
    """The shell condition on `$j` of a report the run wrote: newer than the mark made before the build, or not there
    before it (a file written in the mark's own clock tick is no newer than it)."""
    return ('{ [ "$j" -nt "%s/%s" ] || ! grep -qxF -- "$j" "%s/%s"; }' % (report, START_MARK, report, BEFORE))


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
        return {"GRADLE_USER_HOME": ctx.scratch_dir + "/gradle-home", "MAVEN_USER_HOME": ctx.scratch_dir + "/maven-home"}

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
            narrowed = []
            for task, own in tasks:
                patterns = selection["tests"] + own
                argv += [task] + [p for t in patterns for p in ("--tests", t)]
                if patterns:
                    narrowed.append(task)
            if narrowed:
                env = "PROGON_NARROWED_TASKS=%s " % quote([",".join(narrowed)])
            setup = ["cat > \"%s\" <<'PROGON_GRADLE_EOF'" % init, resource_text(INIT_SCRIPT).rstrip("\n"),
                     "PROGON_GRADLE_EOF"]
        else:
            # A failed test does not stop the build (its later phases, Failsafe, the other modules): the verdict comes
            # from the reports, and the failures Maven then only logs (a fork's timeout, too many flaky tests) from
            # its console.
            argv = ["-B", "-fae", "-Dmaven.repo.local=%s/maven-repository" % ctx.scratch_dir,
                    "-Dsurefire.failIfNoSpecifiedTests=false", "-Dfailsafe.failIfNoSpecifiedTests=false",
                    "-Dit.failIfNoSpecifiedTests=false", "-Dmaven.test.failure.ignore=true"] + options["args"]
            # a selection of one kind of tests selects none of the other: Surefire's -Dtest would run a matching
            # integration test too, so each plugin gets its own patterns, or none of its tests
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
        return "\n".join(['mkdir -p "%s"' % report] + setup + [
            junit.find_clear_fragment(STALE_REPORTS),
            ': > "%s/%s"' % (report, START_MARK),
            "find . -type f %s > \"%s/%s\" 2>/dev/null || :" % (" ".join(_report_files()), report, BEFORE),
            choose,
            "{ printf 'progon: build tool %%s\\n' \"$progon_build\"; %s$progon_sh \"$progon_build\" %s 2>&1; printf '%%s\\n' \"$?\" > "
            "\"%s\"; } | progon_progress > \"%s/%s\""
            % (env, quote(argv), ctx.exit_file, report, STREAM_FILE),
        ] + junit.find_copy_fragment(_report_files(), report, keep=_written(report)))

    def progress_awk(self):
        return resource_text(PROGRESS_AWK)

    def collect(self, report_dir, options, selection):
        report_dir = Path(report_dir)
        sources = Sources(selection.get("sources") or [], selection.get("source_prefix", ""))

        def kwargs_for(path):
            return {"locate": sources.locate(sources.module_of(path))}

        per_file, _ = junit.parse_copied(report_dir, kwargs_for=kwargs_for, by_file=True, suite_from="classname")
        tests = [t for _, file_tests in per_file for t in merge_passed_reruns(file_tests)]
        stream = report_dir / STREAM_FILE
        built, stages = read_console(stream)
        tests += built
        if not any(t["status"] == model.FAILED for t in tests if model.is_counted(t)):
            # without a failed test, a nonzero exit of the build is a failed stage already, with its own reason
            stages = [stage for stage in stages if stage.get("logged")]
        return tests, [model.new_stage("test", "fail", stage["reason"], stream) for stage in stages], None


def _items(name, value):
    """The comma-separated values of a narrowing argument; an empty one is refused (it would select every test)."""
    items = (value or "").split(",")
    if not value or not all(items):
        raise UsageError("jvm: %s needs a value with no empty item (got %r)" % (name, value or ""))
    return items


class Sources:
    """The snapshot's JVM sources: which module owns a source file or a report, and the file a stack frame names."""

    def __init__(self, paths, prefix):
        self.prefix = prefix
        self.owned = {}      # module ("" for the root project) -> its source paths
        for path in paths:
            match = SOURCE_ROOT_RE.search(path)
            if match:
                module = path[:match.start()].strip("/")
                self.owned.setdefault(module, []).append((path, path[match.end():]))
        self.modules = sorted(self.owned, key=len, reverse=True)

    def module_of(self, report_path):
        """The module whose directory holds a report file (the innermost one), None when no source is known."""
        path = report_path[2:] if report_path.startswith("./") else report_path
        for module in self.modules:
            if module == "" or path.startswith(module + "/"):
                return module
        return None

    def locate(self, module):
        """A `locate` hook: the frame of the test's class (`junit.java_frame`), as the path from the repository root
        of the file it names in the report's own module (by its package path, else by its file name, when one file
        has it); else, the module unknown, the one file of that package path in the snapshot; else the frame's
        package path as it is (never another module's file)."""
        frame = junit.java_frame()

        def locate(failure):
            found = frame(failure)
            if not found:
                return None
            relative, line = found
            if module is not None:
                owned = self.owned.get(module, [])
                for test in (lambda tail: tail == relative,
                             lambda tail: posixpath.basename(tail) == posixpath.basename(relative)):
                    hits = [path for path, tail in owned if test(tail)]
                    if len(hits) == 1:
                        return self.prefix + hits[0], line
                    if hits:
                        break
                return relative, line
            hits = [path for paths in self.owned.values() for path, tail in paths if tail == relative]
            return (self.prefix + hits[0], line) if len(hits) == 1 else (relative, line)
        return locate


def merge_passed_reruns(tests):
    """One result for the passed cases of one class and name in one report file, when the file shows that its tests
    were retried (a case with retry attempts): the retry ran them again (Gradle's test-retry reruns a whole
    parameterized method, passed iterations included). In a file without a retry, cases of one name stay apart (two
    dynamic tests of one display name); cases of one name where any failed always stay apart: a pass must not hide a
    failure."""
    if not any(t.get("extra", {}).get("attempts") for t in tests):
        return tests
    groups = {}
    for test in tests:
        groups.setdefault((tuple(test["suite"]), test["name"]), []).append(test)
    result = []
    for test in tests:
        group = groups[(tuple(test["suite"]), test["name"])]
        if len(group) > 1 and all(t["status"] == model.PASSED for t in group) and test is not group[0]:
            continue
        result.append(test)
    return result


def read_console(stream):
    """(build failures, failed steps) the build's console shows, read line by line.

    A `(build)` failure per source file the compiler rejected: its first error's place, the error lines as the
    message; the suite is the file's module (the part of its path before `src/`). A failed step: each of Gradle's
    "What went wrong" that is not a test task's failing tests (nor, with build failures, a compilation), each of
    Maven's "Failed to execute goal" alike, and each failure Surefire or Failsafe only logs as Maven ignores test
    failures (`logged`: a timeout of a fork, too many flaky tests).
    """
    by_file, order, steps = {}, [], []
    wrong = None
    goal = None  # a failed Maven goal whose reason is on the lines after it
    if not Path(stream).is_file():
        return [], []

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
    with open(stream, errors="replace") as handle:
        for raw in handle:
            text = raw.rstrip("\n").strip()
            if wrong is not None:
                if text:
                    wrong.append(text)
                    continue
                steps.append(("gradle", " ".join(wrong)))
                wrong = None
            if goal is not None:
                detail = text[len("[ERROR]"):].strip() if text.startswith("[ERROR]") else None
                if detail is None or detail.startswith(("->", "Failed to execute goal ")):
                    steps.append(("maven", goal))
                    goal = None
                elif detail and not detail.startswith("See "):
                    # the reason, which may be a compiler's error line too (gmavenplus)
                    steps.append(("maven", goal + " " + detail))
                    goal = None
                    compiler_error(text)
                    continue
                else:
                    continue
            if text == "* What went wrong:":
                wrong = []
                continue
            if text.startswith("[ERROR] Failed to execute goal "):
                head = text[len("[ERROR] "):]
                if head.endswith(":"):
                    goal = head
                else:
                    steps.append(("maven", head))
                continue
            logged = MAVEN_LOGGED_RE.match(text)
            if logged:
                steps.append(("logged", logged.group(1)))
                continue
            compiler_error(text)
    if wrong:
        steps.append(("gradle", " ".join(wrong)))
    if goal is not None:
        steps.append(("maven", goal))
    tests = []
    for path in order:
        line, lines = by_file[path]
        module = path.split("/src/", 1)[0] if "/src/" in path else "."
        tests.append(model.new_test("(build)", model.FAILED, [module], message="\n".join(lines), filePath=path,
                                    line=line, rawStatus="build-failed"))
    stages = []
    for source, reason in steps:
        if source != "logged" and (any(mark in reason for mark in TEST_FAILURE_MARKS) or tests and
                                   COMPILATION_RE.search(reason)):
            continue
        stage = {"reason": reason[:STAGE_REASON_MAX]}
        if source == "logged":
            stage["logged"] = True
        if stage not in stages:
            stages.append(stage)
    return tests, stages
