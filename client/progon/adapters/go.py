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
# A place go test prints: a file name or path without spaces, or an absolute path (-fullpath), which may hold them.
PLACE = r"(/[^:\n]*?\.go|[^\s:]+\.go)"
LOCATION_RE = re.compile(r"^\s+" + PLACE + r":(\d+): ?(.*)$")
SKIP_ENTRY_RE = re.compile(r"^" + PLACE + r":(\d+): ")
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
        # The wrapper runs go test once, as it always has (it may bring up services and migrate before it execs it):
        # the places' metadata comes from the runner's own go, in the runner's directory, never through the wrapper.
        # The listing loads the packages go test reported, by their import paths (a wrapper may have changed the
        # directory the selection's patterns are relative to), and every package their tests depend on, with the
        # flags that decide which packages and files there are.
        listing = ["go", "list", "-e", "-deps", "-test", "-f", LISTING_TEMPLATE] + load_flags(flags)
        return "\n".join([
            'mkdir -p "%s"' % report,
            # -fullpath (Go 1.21): an assertion's place is the whole path of its file, also when it is in another
            # package than the test (a helper that does not call t.Helper); an older go test prints the name alone.
            # Told by the version of the image's go.
            "progon_fullpath=; progon_go_minor=$(go env GOVERSION 2>/dev/null | sed -n 's/^go1\\.\\([0-9][0-9]*\\).*/\\1/p')",
            'if [ -n "$progon_go_minor" ] && [ "$progon_go_minor" -ge 21 ]; then progon_fullpath=-fullpath; fi',
            "{ %s $progon_fullpath %s 2>\"%s/stderr.txt\"; printf '%%s\\n' \"$?\" > \"%s\"; } | progon_progress > \"%s/test.jsonl\""
            % (quote(wrapper + ["go", "test", "-json"]), quote(rest), report, ctx.exit_file, report),
            # Places: where go test was started, where the packages and their files are; a listing that fails leaves
            # the places as printed.
            'pwd > "%s/%s"' % (report, WORKDIR_FILE),
            "progon_packages=$(sed -n 's/.*\"Package\":\"\\([^\"]*\\)\".*/\\1/p' \"%s/test.jsonl\" | sort -u)" % report,
            'if [ -n "$progon_packages" ]; then %s $progon_packages > "%s/%s" 2>/dev/null || :; fi'
            % (quote(listing), report, PACKAGES_FILE),
        ])

    def progress_awk(self):
        return resource_text("go_progress.awk")

    def collect(self, report_dir, options, selection):
        stream = Path(report_dir) / STREAM_FILE
        stderr = Path(report_dir) / STDERR_FILE
        events = []
        if stream.is_file():
            with open(stream, encoding="utf-8", errors="replace") as handle:
                events = read_events(handle)
        stderr_text = stderr.read_text(errors="replace") if stderr.is_file() else ""
        tests = parse_events(events, stderr_text)
        place_from_root(tests, Listing.read(Path(report_dir) / PACKAGES_FILE), _workdir(Path(report_dir) / WORKDIR_FILE),
                        wrapped=bool((options or {}).get("wrapper")))
        return tests, [], None


LISTING_TEMPLATE = ('{{.ImportPath}}\t{{.Dir}}\t{{join .GoFiles ","}},{{join .CgoFiles ","}},{{join .TestGoFiles ","}},'
                    '{{join .XTestGoFiles ","}}\t{{with .Module}}{{.Path}}\t{{.Version}}\t{{.Dir}}{{end}}')
LOAD_FLAGS = ("-tags", "-mod", "-modfile", "-overlay")  # go test flags with a value that change which packages and files there are
LOAD_SWITCHES = ("-race", "-asan", "-msan")  # and those without one (each adds the build tag of its name)


def load_flags(flags):
    """The flags of `flags` that `go list` must get to load the packages go test loads: a switch with the value it
    ends with (`-race=false` after `-race`, or over GOFLAGS), given explicitly."""
    result = []
    switches = {}
    index = 0
    while index < len(flags):
        name, value = split_flag(flags[index])
        if name in LOAD_SWITCHES:
            switches[name] = "false" if value in ("false", "0", "f", "F", "FALSE", "False") else "true"
        elif name in LOAD_FLAGS:
            if value is None and index + 1 < len(flags):
                index += 1
                value = flags[index]
            if value is not None:
                result.append("%s=%s" % (name, value))
        index += 1
    return result + ["%s=%s" % (name, value) for name, value in switches.items()]


def _repo_relative(path):
    """`path` (absolute, in the runner) relative to the repository root, or None outside it."""
    path = posixpath.normpath(path)
    if path == REPO_ROOT:
        return ""
    return path[len(REPO_ROOT) + 1:] if path.startswith(REPO_ROOT + "/") else None


class Listing:
    """What `go list -deps -test` told of the packages inside the snapshot: each import path's directory from the
    repository root and its Go files (a path listed in two directories is not told), each module's directory under
    the names -trimpath gives its files (`path@version` for a module required at a version, `path` otherwise), and
    in how many packages each file name is."""

    def __init__(self, packages=None, modules=None, names=None, conflicts=None):
        self.packages = packages or {}
        self.modules = modules or {}
        self.conflicts = set(conflicts or ())  # import paths listed in two directories: their places are not told
        if names is None:  # in how many directories each file name is
            names = {}
            for directory, files in self.packages.values():
                for name in files:
                    names[name] = names.get(name, 0) + 1
        self.names = names

    @classmethod
    def read(cls, path):
        packages, modules, ambiguous, physical = {}, {}, set(), set()

        def put(table, key, value):
            if key in table and table[key][0] != value[0]:
                ambiguous.add(key)
            else:
                table[key] = (value[0], table.get(key, (None, set()))[1] | value[1])

        if path.is_file():
            for line in path.read_text(errors="replace").splitlines():
                fields = line.split("\t")
                if len(fields) < 3 or not fields[0]:
                    continue
                package = fields[0].split(" [", 1)[0]  # a test variant: `pkg [pkg.test]`
                files = {name for name in fields[2].strip().split(",") if name}
                directory = fields[1].strip()
                physical |= {(directory, name) for name in files}  # outside the snapshot too: a name is not unique
                relative = _repo_relative(directory) if directory else None
                if relative is None:
                    continue
                put(packages, package, (relative, files))
                if len(fields) >= 6 and fields[3]:
                    module, version = fields[3], fields[4]
                    if version and package.startswith(module):
                        # -trimpath names a versioned module's files `path@version/...`: also when vendored, where
                        # the module has no directory of its own and the package's is the one to use
                        put(packages, module + "@" + version + package[len(module):], (relative, files))
                    module_dir = _repo_relative(fields[5].strip()) if fields[5].strip() else None
                    if module_dir is not None:
                        put(modules, module + ("@" + version if version else ""), (module_dir, set()))
        for key in ambiguous:
            packages.pop(key, None)
            modules.pop(key, None)
        names = {}
        for directory, name in physical:
            names[name] = names.get(name, 0) + 1
        return cls(packages, {k: v[0] for k, v in modules.items()}, names, ambiguous)


def _workdir(path):
    """The directory go test ran in, from the repository root; None when not recorded."""
    if not path.is_file():
        return None
    return _repo_relative(path.read_text(errors="replace").strip())


def _module_path(file_path, listing):
    """A path as -trimpath prints it from the repository root: a listed package's import path then the file, or a
    module's `path@version` (or `path`) then the file's path in the module; None when the listing tells neither."""
    directory, _, name = file_path.rpartition("/")
    if directory in listing.conflicts:
        return None  # two directories: the module's would only guess
    entry = listing.packages.get(directory)
    if entry is not None:
        return posixpath.join(entry[0], name)
    for module in sorted(listing.modules, key=len, reverse=True):
        if file_path.startswith(module + "/"):
            return posixpath.normpath(posixpath.join(listing.modules[module], file_path[len(module) + 1:]))
    return None


def _trimmed_frame(trace, listing):
    """(path from the repository root, line) of a trace's first -trimpath frame the listing tells, or None."""
    for frame, line in TRIMMED_FRAME_RE.findall(trace):
        resolved = _module_path(frame, listing)
        if resolved:
            return resolved, int(line)
    return None


def _ends_with(path, tail):
    """Whether `path` ends with `tail`, by whole path components."""
    parts, end = path.split("/"), [p for p in tail.split("/") if p not in ("", ".")]
    return len(parts) >= len(end) and parts[len(parts) - len(end):] == end


def _build_place(file_path, build, listing, workdir, wrapped):
    """A compiler error's place from the repository root, never another file: the file of the package whose build
    failed (`FailedBuild`) that the path names; else, when go test ran where the runner started it (no wrapper),
    the path joined to that directory; else the path as the compiler printed it."""
    name = posixpath.basename(file_path)
    if build in listing.packages:
        directory, files = listing.packages[build]
        whole = posixpath.join(directory, name) if directory else name
        if name in files and _ends_with(whole, file_path):
            return whole
    if workdir is not None and not wrapped:
        return posixpath.normpath(posixpath.join(workdir, file_path))
    return file_path


def place_from_root(tests, listing, workdir, wrapped=False):
    """Make every test's place a path from the repository root. With -fullpath `go test` prints an assertion (t.Error,
    t.Fatal, t.Skip, in a subtest too) at its file's absolute path (-trimpath: the import path or the module), an
    older go test at the file's name alone; a compiler error is relative to the directory go test ran in; a panic's
    frame is absolute (-trimpath: the import path or the module). A place outside the repository, or one the listing
    does not tell, stays as printed: a file's name alone is put in its test's package directory only when that
    package has a file of that name and no other listed package has one."""
    if not isinstance(listing, Listing):
        listing = Listing({k: v for k, v in (listing or {}).items()})
    for test in tests:
        file_path = test.get("filePath")
        if (test.get("extra") or {}).pop("placeFromLog", False) and test.get("trace"):
            frame = _trimmed_frame(test["trace"], listing)  # the panic's frame before the logged line
            if frame is not None:
                test["filePath"], test["line"] = frame
                continue
        if not file_path:
            frame = _trimmed_frame(test.get("trace") or "", listing)  # a -trimpath frame: the first one told
            if frame is not None:
                test["filePath"], test["line"] = frame
            continue
        if file_path.startswith("/"):
            relative = _repo_relative(file_path)
            if relative:
                test["filePath"] = relative
            continue
        package = (test.get("extra") or {}).get("package") or (test.get("suite") or [""])[0]
        if test.get("rawStatus") == "build-failed":
            build = (test.get("extra") or {}).get("build") or package
            test["filePath"] = _build_place(file_path, build, listing, workdir, wrapped)
            continue
        if "/" in file_path:
            test["filePath"] = _module_path(file_path, listing) or file_path
            continue
        directory, files = listing.packages.get(package, (None, ()))
        if directory is not None and file_path in files and listing.names.get(file_path) == 1:
            test["filePath"] = posixpath.join(directory, file_path) if directory else file_path


class _Test:
    def __init__(self, package, name):
        self.package = package
        self.name = name
        self.action = None
        self.elapsed = 0.0
        self.output = []
        self.errors = set()  # the output lines go test marked as an error's (OutputType, Go 1.27)
        self.typed = False
        self.line_type = None  # the type of the line being assembled from fragments (go test splits a long line)
        self.line_parts = []

    def add_output(self, text, output_type):
        """One output event: test2json splits a long line into fragments (`error`, then `error-continue`), so a
        line's type is its first fragment's, given to the whole line once it is complete."""
        self.output.append(text)
        if output_type is not None:
            self.typed = True
        if not self.line_parts:
            self.line_type = output_type
        self.line_parts.append(text)
        if text.endswith("\n"):
            if self.line_type == "error":
                self.errors.add("".join(self.line_parts).rstrip("\n").split("\n", 1)[0])
            self.line_parts = []


def read_events(lines):
    """Decode JSON lines, skipping ordinary output and incomplete records."""
    events = []
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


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
            test.add_output(event.get("Output", ""), event.get("OutputType"))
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
        message, file_path, line = _message(output, test.errors if test.typed else None)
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
            elif test.typed and file_path is None:  # only logs before the panic: the panic is the failure
                message = "%s\n%s" % (_first_line(output, PANIC_RE), message)
        logged = False
        if trace and (file_path is None or not test.typed):
            # the panic's frame, when it has one in the snapshot, over a line an older go test does not mark as the
            # failure's (a t.Log before the panic would be taken otherwise)
            frame_path, frame_line = _trace_location(trace)
            if frame_path is not None or file_path is None:
                file_path, line = frame_path, frame_line
            else:
                logged = True  # a -trimpath frame, which the listing resolves later, goes before it too
        if test.action is None and raw != "timeout":
            status, raw = model.OTHER, "incomplete"
        children = [n for n in names_by_package[test.package] if n.startswith(test.name + "/")]
        extra = {"package": test.package, "output": _tail(_before_panic(output))}
        if logged:
            extra["placeFromLog"] = True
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
                                             extra={"package": package,
                                                    "build": (failed or package).split(" [", 1)[0]}))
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


def _message(output, errors=None):
    """Assertion lines: `file.go:N: text` plus their continuation lines; the place is the first one's. When go test
    marks which lines are an error's (`errors`: the OutputType "error" lines, Go 1.27), those come first and the place
    is the first error's, so a t.Log before it is not taken for the failure (and a test that only logged before a
    panic has no place here: the panic's frame gives it); an older go test does not tell, and the first line is
    taken."""
    entries = []  # (an error's, its lines, its place)
    capturing = False
    indent = 0
    for raw in output.splitlines():
        if FRAMING_RE.match(raw):
            capturing = False
            continue
        if capturing and raw.strip() and len(raw) - len(raw.lstrip()) > indent:
            entries[-1][1].append(raw.strip())  # a continuation, even one that looks like a place
            continue
        match = LOCATION_RE.match(raw)
        if match:
            is_error = errors is not None and (raw in errors or raw + "\n" in errors)
            entries.append((is_error, ["%s:%s: %s" % (match.group(1), match.group(2), match.group(3))],
                            (match.group(1), int(match.group(2)))))
            capturing = True
            indent = len(raw) - len(raw.lstrip())
            continue
        capturing = False
    if errors is not None:
        failing = [e for e in entries if e[0]]
        ordered = failing + [e for e in entries if not e[0]]
        place = failing[0][2] if failing else (None, None)
    else:
        ordered = entries
        place = entries[0][2] if entries else (None, None)
    lines = [line for entry in ordered for line in entry[1]]
    return "\n".join(lines) or None, place[0], place[1]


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


TRACE_FRAME_RE = re.compile(r"^\t/work/repo/(.+?\.go):(\d+)")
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


COMPILER_RE = re.compile(r"^([^\s:#][^:\n]*?\.go):(\d+)(?::\d+)?: ")  # relative to go's directory: may hold spaces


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
