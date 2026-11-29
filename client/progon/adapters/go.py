"""Go stack adapter: `go test -json`, parsed from the test2json event stream."""

import json
import posixpath
import re
from pathlib import Path

from .. import model
from ..errors import UsageError
from .base import Adapter, check_allowed, quote, resource_text, split_flag

STREAM_FILE = "test.jsonl"
STDERR_FILE = "stderr.txt"
# Where each package of the run is (`go list`: import path, directory) and where `go test` ran (`pwd`): a place
# `go test` prints relative to a package or to its own directory becomes a path from the repository root.
PACKAGES_FILE = "packages.tsv"
WORKDIR_FILE = "workdir.txt"
REPO_ROOT = "/work/repo"

# Flags a profile may let callers pass through, and whether each takes a value.
KNOWN_FLAGS = {"-run": True, "-skip": True, "-count": True, "-short": False, "-tags": True, "-race": False,
               "-shuffle": True, "-failfast": False, "-cpu": True}
DEFAULT_ALLOW = ["-run", "-skip", "-count", "-short", "packages"]
OUTPUT_TAIL_LINES = 50
BUILD_MESSAGE_LINES = 40  # compiler output kept as the message of a (build) failure
FRAMING_RE = re.compile(r"^\s*(=== (RUN|PAUSE|CONT|NAME)|--- (PASS|FAIL|SKIP):)")
LOCATION_RE = re.compile(r"^\s+([^\s:]+\.go):(\d+): ?(.*)$")
SKIP_ENTRY_RE = re.compile(r"^([^\s:]+\.go):(\d+): ")
GOROUTINE_RE = re.compile(r"^goroutine \d+ \[")
TIMEOUT_RE = re.compile(r"^panic: test timed out after (\S+)")
PANIC_RE = re.compile(r"^panic: ")
RUNNING_TEST_RE = re.compile(r"^\t\t(\S+) \(")


class GoAdapter(Adapter):
    name = "go"
    go_modules = True

    def validate_options(self, options, fail):
        allowed = {"parallel", "flags", "mod_download", "goflags", "wrapper"}
        for key in options:
            if key not in allowed:
                fail(key, "unknown option (known: %s)" % ", ".join(sorted(allowed)))
        result = {"parallel": None, "flags": [], "mod_download": True, "goflags": None, "wrapper": []}
        if "parallel" in options:
            value = options["parallel"]
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 256:
                fail("parallel", "must be an integer 1..256 (go test -p)")
            result["parallel"] = value
        if "flags" in options:
            flags = options["flags"]
            if not isinstance(flags, list) or not all(isinstance(f, str) and f.startswith("-") for f in flags):
                fail("flags", "must be a list of go test flags")
            for flag in flags:
                if split_flag(flag)[0] in ("-json", "-timeout", "-p"):
                    fail("flags", "%s is set by progon" % flag)
            result["flags"] = list(flags)
        if "mod_download" in options:
            if not isinstance(options["mod_download"], bool):
                fail("mod_download", "must be true or false")
            result["mod_download"] = options["mod_download"]
        if "wrapper" in options:
            wrapper = options["wrapper"]
            if not isinstance(wrapper, list) or not wrapper or not all(isinstance(a, str) and a for a in wrapper):
                fail("wrapper", "must be a non-empty command, e.g. [\"sh\", \"scripts/harness.sh\"]")
            result["wrapper"] = list(wrapper)
        if "goflags" in options:
            if not isinstance(options["goflags"], str):
                fail("goflags", "must be a string (GOFLAGS)")
            result["goflags"] = options["goflags"]
        return result

    def validate_selection(self, selection, fail):
        for key in selection:
            if key not in ("default", "allow"):
                fail(key, "unknown key (known: allow, default)")
        default = selection.get("default", ["./..."])
        if not isinstance(default, list) or not default or not all(isinstance(p, str) and p for p in default):
            fail("default", "must be a non-empty list of package patterns")
        allow = selection.get("allow", DEFAULT_ALLOW)
        if not isinstance(allow, list):
            fail("allow", "must be a list")
        for flag in allow:
            if flag != "packages" and flag not in KNOWN_FLAGS:
                fail("allow", "unknown flag %r (known: %s, packages)" % (flag, ", ".join(sorted(KNOWN_FLAGS))))
        return {"default": list(default), "allow": list(allow)}

    def parse_narrowing(self, args, profile):
        allow = profile.selection["allow"]
        flags = []
        packages = []
        index = 0
        while index < len(args):
            token = args[index]
            if token.startswith("-"):
                name, value = split_flag(token)
                if name not in KNOWN_FLAGS:
                    raise UsageError("go: unknown narrowing flag %s" % name)
                check_allowed(name, allow, "go")
                if KNOWN_FLAGS[name]:
                    if value is None:
                        index += 1
                        if index >= len(args):
                            raise UsageError("go: %s needs a value" % name)
                        value = args[index]
                    flags += [name, value]
                elif value is not None:
                    raise UsageError("go: %s takes no value" % name)
                else:
                    flags.append(name)
            else:
                check_allowed("packages", allow, "go")
                if token.startswith("/") or ".." in Path(token).parts:
                    raise UsageError("go: package pattern must be relative to the module: %s" % token)
                packages.append(token)
            index += 1
        return {"flags": flags, "packages": packages or list(profile.selection["default"])}

    def describe_selection(self, selection):
        return " ".join(selection["flags"] + selection["packages"])

    def environment(self, profile, ctx):
        env = {
            "GOCACHE": ctx.scratch_dir + "/go/cache",
            "GOPATH": ctx.scratch_dir + "/go/path",
            "GOMODCACHE": ctx.scratch_dir + "/go/path/pkg/mod",
            "GOTOOLCHAIN": "local",
        }
        if profile.options["goflags"] is not None:
            env["GOFLAGS"] = profile.options["goflags"]
        return env

    def preparation(self, profile, ctx):
        if not profile.options["mod_download"]:
            return []
        return ["if [ -f go.mod ] && [ ! -d vendor ]; then go mod download; fi"]

    def test_fragment(self, profile, selection, ctx):
        wrapper = list(profile.options["wrapper"])
        rest = ["-timeout", "%ds" % profile.test_timeout_seconds]
        if profile.options["parallel"] is not None:
            rest += ["-p", profile.options["parallel"]]
        flags = profile.options["flags"] + selection["flags"]
        rest += flags + selection["packages"]
        report = ctx.report_dir
        # The listing loads the packages as go test does: through the same wrapper, with the same flags that decide
        # which packages and files there are.
        listing = wrapper + ["go", "list", "-e", "-f", LISTING_TEMPLATE] + load_flags(flags) + selection["packages"]
        return "\n".join([
            'mkdir -p "%s"' % report,
            # -fullpath (Go 1.21): an assertion's place is the whole path of its file, also when it is in another
            # package than the test (a helper that does not call t.Helper); an older go test prints the name alone.
            "progon_fullpath=; if go help testflag 2>/dev/null | grep -q -e '-fullpath'; then progon_fullpath=-fullpath; fi",
            "{ %s $progon_fullpath %s 2>\"%s/stderr.txt\"; printf '%%s\\n' \"$?\" > \"%s\"; } | progon_progress > \"%s/test.jsonl\""
            % (quote(wrapper + ["go", "test", "-json"]), quote(rest), report, ctx.exit_file, report),
            # Places: where the packages and their files are, and where go test ran (a wrapper may change it); a
            # listing that fails leaves the places as printed.
            '%s > "%s/%s" 2>/dev/null || :' % (quote(wrapper + ["sh", "-c", "pwd"]) if wrapper else "pwd", report,
                                                WORKDIR_FILE),
            '%s > "%s/%s" 2>/dev/null || :' % (quote(listing), report, PACKAGES_FILE),
        ])

    def progress_awk(self):
        return resource_text("go_progress.awk")

    def collect(self, report_dir, options, selection):
        stream = Path(report_dir) / STREAM_FILE
        stderr = Path(report_dir) / STDERR_FILE
        events = []
        if stream.is_file():
            with open(stream, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        events.append(event)
        stderr_text = stderr.read_text(errors="replace") if stderr.is_file() else ""
        tests = parse_events(events, stderr_text)
        place_from_root(tests, _package_dirs(Path(report_dir) / PACKAGES_FILE), _workdir(Path(report_dir) / WORKDIR_FILE))
        return tests, [], None


LISTING_TEMPLATE = ('{{.ImportPath}}\t{{.Dir}}\t{{join .GoFiles ","}},{{join .CgoFiles ","}},{{join .TestGoFiles ","}},'
                    '{{join .XTestGoFiles ","}}')
LOAD_FLAGS = ("-tags", "-mod", "-modfile")  # go test flags that change which packages and files there are


def load_flags(flags):
    """The flags of `flags` that `go list` must get to load the packages go test loads."""
    result = []
    index = 0
    while index < len(flags):
        name, value = split_flag(flags[index])
        if name in LOAD_FLAGS:
            if value is None and index + 1 < len(flags):
                index += 1
                value = flags[index]
            if value is not None:
                result.append("%s=%s" % (name, value))
        index += 1
    return result


def _repo_relative(path):
    """`path` (absolute, in the runner) relative to the repository root, or None outside it."""
    path = posixpath.normpath(path)
    if path == REPO_ROOT:
        return ""
    return path[len(REPO_ROOT) + 1:] if path.startswith(REPO_ROOT + "/") else None


def _package_dirs(path):
    """{import path: (directory from the repository root, its Go file names)} of `go list`'s listing; {} without
    one."""
    dirs = {}
    if path.is_file():
        for line in path.read_text(errors="replace").splitlines():
            package, _, rest = line.partition("\t")
            directory, _, files = rest.partition("\t")
            relative = _repo_relative(directory.strip()) if directory.strip() else None
            if package and relative is not None:
                dirs[package] = (relative, {name for name in files.strip().split(",") if name})
    return dirs


def _workdir(path):
    """The directory go test ran in, from the repository root; None when not recorded."""
    if not path.is_file():
        return None
    return _repo_relative(path.read_text(errors="replace").strip())


def _module_path(file_path, package_dirs):
    """A path as -trimpath prints it (the import path, then the file) from the repository root; None when no listed
    package is its directory."""
    directory, _, name = file_path.rpartition("/")
    entry = package_dirs.get(directory)
    return posixpath.join(entry[0], name) if entry is not None else None


def place_from_root(tests, package_dirs, workdir):
    """Make every test's place a path from the repository root. With -fullpath `go test` prints an assertion (t.Error,
    t.Fatal, t.Skip, in a subtest too) at its file's absolute path (-trimpath: the import path), an older go test at
    the file's name alone; a compiler error is relative to the directory go test ran in; a panic's frame is absolute
    (-trimpath: the import path). A place outside the repository, or one the listing does not tell, stays as
    printed: a file's name is put in its test's package directory only when the package has a file of that name."""
    for test in tests:
        file_path = test.get("filePath")
        if not file_path:
            if test.get("trace"):  # a -trimpath frame: the first one of a listed package
                for frame, line in TRIMMED_FRAME_RE.findall(test["trace"]):
                    resolved = _module_path(frame, package_dirs)
                    if resolved:
                        test["filePath"], test["line"] = resolved, int(line)
                        break
            continue
        if file_path.startswith("/"):
            relative = _repo_relative(file_path)
            if relative:
                test["filePath"] = relative
            continue
        if test.get("rawStatus") == "build-failed":
            if workdir is not None:
                test["filePath"] = posixpath.normpath(posixpath.join(workdir, file_path))
            continue
        if "/" in file_path:
            test["filePath"] = _module_path(file_path, package_dirs) or file_path
            continue
        package = (test.get("extra") or {}).get("package") or (test.get("suite") or [""])[0]
        directory, files = package_dirs.get(package, (None, ()))
        if directory is not None and file_path in files:
            test["filePath"] = posixpath.join(directory, file_path) if directory else file_path


class _Test:
    def __init__(self, package, name):
        self.package = package
        self.name = name
        self.action = None
        self.elapsed = 0.0
        self.output = []


def parse_events(events, stderr_text=""):
    """test2json events → normalized tests, in first-seen order."""
    tests = {}
    order = []
    package_output = {}
    package_action = {}
    package_order = []
    build_output = {}
    failed_builds = {}

    def get(package, name):
        key = (package, name)
        if key not in tests:
            tests[key] = _Test(package, name)
            order.append(key)
        return tests[key]

    for event in events:
        action = event.get("Action")
        if action in ("build-output", "build-fail"):
            import_path = event.get("ImportPath", "")
            if action == "build-output":
                build_output.setdefault(import_path, []).append(event.get("Output", ""))
            continue
        package = event.get("Package", "")
        name = event.get("Test")
        if package not in package_output:
            package_output[package] = []
            package_order.append(package)
        if not name:
            if action == "output":
                package_output[package].append(event.get("Output", ""))
            elif action in ("pass", "fail", "skip"):
                package_action[package] = action
                if event.get("FailedBuild"):
                    failed_builds[package] = event["FailedBuild"]
            continue
        test = get(package, name)
        if action == "output":
            test.output.append(event.get("Output", ""))
        elif action in ("pass", "fail", "skip"):
            test.action = action
            test.elapsed = float(event.get("Elapsed") or 0)

    # A binary that hits -timeout panics; test2json attributes that output to a running
    # test or to the package. Either way the panic lists the running tests.
    timed_out = {}
    for package, lines in package_output.items():
        text = "".join(lines)
        running = _timed_out_tests(text)
        if running is not None:
            timed_out[package] = (running, text)
    for key in order:
        test = tests[key]
        if test.package in timed_out:
            continue
        text = "".join(test.output)
        running = _timed_out_tests(text)
        if running is not None:
            timed_out[test.package] = (running | {test.name}, text)

    result = []
    names_by_package = {}
    for package, name in order:
        names_by_package.setdefault(package, set()).add(name)

    for key in order:
        test = tests[key]
        output = "".join(test.output)
        status, raw = _status(test.action)
        message, file_path, line = _message(output)
        if status == model.SKIPPED and message:
            message, file_path, line = _skip_reason(message)
        trace = None
        if test.action is None and test.package in timed_out:
            running, text = timed_out[test.package]
            if test.name in running or not running:
                status, raw = model.FAILED, "timeout"
                message = message or _first_line(text, TIMEOUT_RE)
                trace = own_goroutines(text, test.name)
        elif status == model.FAILED and _has_panic(output):
            trace = own_goroutines(output, test.name)
            if not message:
                message = _first_line(output, PANIC_RE)
        if trace and file_path is None:
            file_path, line = _trace_location(trace)
        if test.action is None and raw != "timeout":
            status, raw = model.OTHER, "incomplete"
        children = [n for n in names_by_package[test.package] if n.startswith(test.name + "/")]
        extra = {"package": test.package, "output": _tail(_before_panic(output))}
        parent = test.name.rsplit("/", 1)[0] if "/" in test.name else None
        if parent:
            extra["parent"] = parent
        if children:
            extra["hasChildren"] = True
            extra["descendantFailed"] = any(
                _status(tests[(test.package, child)].action)[0] == model.FAILED
                or (tests[(test.package, child)].action is None and test.package in timed_out)
                for child in children)
        result.append(model.new_test(test.name, status, [test.package], round(test.elapsed * 1000),
                                     message=message, trace=trace, filePath=file_path, line=line,
                                     rawStatus=raw, extra=extra))

    tested = {package for package, _ in order}
    for package in package_order:
        action = package_action.get(package)
        if package in failed_builds or (package and _build_lines(build_output, package)):
            # `FailedBuild` names the build that failed: the package itself, or a dependency it imports (a
            # compile error there, or a module that could not be fetched), whose output is under its own path.
            failed = failed_builds.get(package)
            lines = build_output.get(failed, []) if failed else []
            if not lines:
                lines = _build_lines(build_output, package)
            if not lines:
                lines = _stderr_build_lines(stderr_text, package)
            if not lines and failed:
                lines = _stderr_build_lines(stderr_text, failed.split(" ", 1)[0])
            if not lines:
                lines = package_output.get(package, [])
            if action == "fail" or package in failed_builds:
                text = _bounded(_compiler_message(lines), BUILD_MESSAGE_LINES)
                file_path, line_no = _compiler_location(text)
                result.append(model.new_test("(build)", model.FAILED, [package], message=text or "build failed",
                                             filePath=file_path, line=line_no, rawStatus="build-failed",
                                             extra={"package": package}))
            continue
        if action != "fail":
            continue
        has_failed_test = any(t["status"] == model.FAILED and (t.get("extra") or {}).get("package") == package
                              for t in result)
        if has_failed_test:
            continue
        text = "".join(package_output.get(package, []))
        if package not in tested and not text.strip():
            text = "\n".join(_stderr_build_lines(stderr_text, package))
        trace = own_goroutines(text, None) if _has_panic(text) else None
        file_path, line = _trace_location(trace) if trace else (None, None)  # a panic in init or TestMain
        result.append(model.new_test("(package)", model.FAILED, [package],
                                     message=_package_message(text), trace=trace, filePath=file_path, line=line,
                                     rawStatus="package-failed", extra={"package": package, "output": _tail(_before_panic(text))}))
    return result


def _status(action):
    if action == "pass":
        return model.PASSED, "pass"
    if action == "fail":
        return model.FAILED, "fail"
    if action == "skip":
        return model.SKIPPED, "skip"
    return model.OTHER, None


def _message(output):
    """Assertion lines: `file.go:N: text` plus their continuation lines."""
    lines = []
    file_path = None
    line_no = None
    capturing = False
    indent = 0
    for raw in output.splitlines():
        if FRAMING_RE.match(raw):
            capturing = False
            continue
        match = LOCATION_RE.match(raw)
        if match:
            if file_path is None:
                file_path, line_no = match.group(1), int(match.group(2))
            lines.append("%s:%s: %s" % (match.group(1), match.group(2), match.group(3)))
            capturing = True
            indent = len(raw) - len(raw.lstrip())
            continue
        if capturing and raw.strip() and len(raw) - len(raw.lstrip()) > indent:
            lines.append(raw.strip())
        else:
            capturing = False
    return "\n".join(lines) or None, file_path, line_no


def _skip_reason(message):
    """The last `file.go:N: text` entry of a skipped test: t.Skip logs like t.Log, after any earlier logs."""
    lines = message.split("\n")
    entries = [i for i, l in enumerate(lines) if SKIP_ENTRY_RE.match(l)]
    if not entries:
        return message, None, None
    match = SKIP_ENTRY_RE.match(lines[entries[-1]])
    return "\n".join(lines[entries[-1]:]), match.group(1), int(match.group(2))


def _has_panic(text):
    return any(PANIC_RE.match(line) for line in text.splitlines())


def _first_line(text, pattern):
    for line in text.splitlines():
        if pattern.match(line):
            return line.strip()
    return None


def _timed_out_tests(text):
    """For a package whose binary hit -timeout: the names under `running tests:`, else None."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if TIMEOUT_RE.match(line):
            running = set()
            for follow in lines[index + 1:]:
                if follow.strip() == "running tests:":
                    continue
                match = RUNNING_TEST_RE.match(follow)
                if not match:
                    break
                running.add(match.group(1))
            return running
    return None


def _split_goroutines(text):
    """Header lines before the first goroutine, then one block per goroutine."""
    header = []
    blocks = []
    current = None
    for line in text.splitlines():
        if GOROUTINE_RE.match(line):
            current = [line]
            blocks.append(current)
        elif current is not None:
            if line.strip() == "" and current and current[-1].strip() == "":
                continue
            current.append(line)
        else:
            header.append(line)
    return header, [[l for l in block if l.strip() or False] for block in blocks]


def own_goroutines(text, test_name):
    """The panic or timeout header plus only the goroutines running `test_name`.

    A goroutine belongs to a test when one of its frames is the test function
    or a closure inside it (`pkg.TestX(`, `pkg.TestX.func1(`). With no test
    name, or no matching goroutine, the first goroutine is kept: for a panic
    it is the panicking one.
    """
    header, blocks = _split_goroutines(text)
    keep_header = []
    for line in header:
        if PANIC_RE.match(line) or line.startswith("\t") or line.strip() == "running tests:" or keep_header and line.strip():
            if not FRAMING_RE.match(line):
                keep_header.append(line)
    selected = []
    if test_name:
        top = test_name.split("/", 1)[0]
        frame = re.compile(r"\." + re.escape(top) + r"(\.func\d+)*(\.\d+)*\(")
        selected = [block for block in blocks if any(frame.search(line) for line in block)]
    if not selected and blocks:
        selected = [blocks[0]]
    parts = ["\n".join(keep_header).strip()] + ["\n".join(block).strip() for block in selected]
    text = "\n\n".join(p for p in parts if p)
    return text or None


TRACE_FRAME_RE = re.compile(r"^\t/work/repo/(\S+?):(\d+)")
TRIMMED_FRAME_RE = re.compile(r"^\t([^/\s][^\s:]*\.go):(\d+)", re.M)


def _trace_location(trace):
    """The first stack frame inside the snapshot: where the panic or hang is."""
    for line in trace.splitlines():
        match = TRACE_FRAME_RE.match(line)
        if match:
            return match.group(1), int(match.group(2))
    return None, None


def _before_panic(text):
    """Output up to a panic: the goroutine dump that follows is reduced to `trace` instead."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if PANIC_RE.match(line):
            return "".join(lines[:index])
    return text


def _tail(text, count=OUTPUT_TAIL_LINES):
    lines = [l for l in text.splitlines() if l.strip()]
    return "\n".join(lines[-count:])


def _build_lines(build_output, package):
    lines = []
    for import_path, chunk in build_output.items():
        if import_path == package or import_path.startswith(package + " ") or import_path.startswith(package + ".test"):
            lines += chunk
    return lines


def _stderr_build_lines(stderr_text, package):
    """Compiler output in go test's stderr: the `# package` block."""
    lines = stderr_text.splitlines()
    result = []
    capturing = False
    for line in lines:
        if line.startswith("# "):
            capturing = line[2:].split(" ", 1)[0] == package
            if capturing:
                result.append(line)
            continue
        if capturing:
            result.append(line)
    return result


COMPILER_RE = re.compile(r"^(\S+\.go):(\d+)(?::\d+)?: ")


def _compiler_message(chunks):
    """Compiler error lines without the `# package` headers, each line once, in order."""
    seen = set()
    lines = []
    for line in "".join(chunks).splitlines():
        if not line.strip() or line.startswith("# ") or line.startswith("FAIL") or line in seen:
            continue
        seen.add(line)
        lines.append(line.rstrip())
    return "\n".join(lines)


def _bounded(text, count):
    """The first `count` lines of `text`, and a line saying how many more there were."""
    lines = text.splitlines()
    if len(lines) <= count:
        return text
    return "\n".join(lines[:count] + ["... %d more line(s) in go/test.jsonl" % (len(lines) - count)])


def _compiler_location(text):
    for line in text.splitlines():
        match = COMPILER_RE.match(line)
        if match:
            return match.group(1), int(match.group(2))
    return None, None


def _package_message(text):
    for line in text.splitlines():
        if TIMEOUT_RE.match(line) or PANIC_RE.match(line):
            return line.strip()
    lines = [l for l in text.splitlines() if l.strip() and not l.startswith(("FAIL", "ok ", "PASS"))]
    return "\n".join(lines[-10:]) or "package failed without a failing test"
