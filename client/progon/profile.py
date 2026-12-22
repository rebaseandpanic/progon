"""Declarative project profiles: loading, validation and per-invocation overrides.

A profile is a TOML file named `<project>.toml`. It declares the snapshot
layout and one table per test kind (`[kind.<name>]`). Every error names the
file and the key. See docs/profiles.md for the reference.
"""

import math
import os
import re
import tomllib
from pathlib import Path

from . import files
from .errors import ProgonError
from .snapshot import reserved as reserved_paths

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
ALIAS_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
MACHINE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,254}$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:@+-]{0,254}$")
# a folder of .progon/images/: one path component that is also a component of a Docker reference
IMAGE_BUILD_RE = re.compile(r"^(?=.{1,64}\Z)[a-z0-9]+([._-][a-z0-9]+)*\Z")
IMAGE_BUILD_TIMEOUT = (60, 86400, 5400)  # image_build_timeout_seconds: minimum, maximum, default

# Keys a kind may set, with their checker and default. [defaults] takes the same keys.
RUN_KEYS = {
    "adapter": None,
    "image": None,
    "image_build": None,
    "image_build_timeout_seconds": IMAGE_BUILD_TIMEOUT[2],
    "prepare_image": True,
    "cpu": 2,
    "memory_mib": 2048,
    "disk_gib": 4,
    "network": "none",
    "timeout_seconds": 1800,
    "test_timeout_seconds": 600,
    "stall_timeout_seconds": 0,
    "quota_wait_seconds": 0,
    "progress_interval_seconds": 15,
    "workdir": ".",
    "env": {},
    "prepare": [],
    "options": {},
    "selection": {},
    "fixture": [],
    "broker": False,
    "git_history": False,
    "internal_network": False,
    "port_relay": False,
    "host_gateway": False,
    "broker_cpu": 0,
    "broker_memory_mib": 0,
    "broker_refusal": "report",
    "buildkit": False,
    "buildkit_cpu": 1,
    "buildkit_memory_mib": 1024,
    "nuget_cache": False,
    "pids_limit": None,
    "incremental": True,
    "netrc": False,
    "netrc_env": {},
    "image_setup": [],
    "runner_alias": None,
    "skipped": "warn",
    "skipped_allow": [],
    "ignore_tests": [],
    "files": [],
}

# Variables progon-server gives every runner (its protocol §3): a profile cannot override them.
SERVER_ENV = ("PROGON_GRANT_ID", "PROGON_SHARED_GID")
# Set by progon-server for a run with buildkit = true (its protocol §6).
BUILDKIT_ENV = ("BUILDX_BUILDER", "BUILDX_CONFIG", "PROGON_BUILDKIT_HOST")
# The runner script's own variables (progon.script): its directories R, P and W, HOSTNAME (the runner's container,
# for the grant network), every PROGON_* name and its working variables progon_* (pids it signals among them). A
# value from the profile or from a prepare step would redirect it.
RUNNER_VARIABLES = ("R", "P", "W", "HOSTNAME")
RUNNER_PREFIXES = ("PROGON_", "progon_")


def runner_variable(name):
    return name in RUNNER_VARIABLES or name.startswith(RUNNER_PREFIXES)
FIXTURE_KEYS = {"name", "image", "cpu", "memory_mib", "env", "command", "ready", "ready_timeout_seconds",
                "init", "pull", "tmpfs", "aliases", "network"}
FIXTURE_NETWORKS = ("request", "internal", "both")
# What a refusal of the broker does to the run: "report" lists it in the summary, "fail" ends the run at once.
BROKER_REFUSAL_MODES = ("report", "fail")
DNS_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9_.-]{0,251}[a-z0-9])?$")
MIN_CPU = 0.001  # the smallest CPU a request carries: budgets are sent rounded to three decimals
LIMIT_KEYS = {"max_cpu", "max_memory_mib", "max_timeout_seconds", "max_test_timeout_seconds"}
SOURCE_KEYS = {"repo", "dest", "exclude"}
TOP_KEYS = {"schema", "root", "source", "snapshot", "defaults", "limits", "kind"}


class _Checker:
    def __init__(self, file):
        self.file = file

    def fail(self, key, message):
        raise ProgonError("profile", "%s: %s: %s" % (self.file, key, message))

    def table(self, value, key):
        if not isinstance(value, dict):
            self.fail(key, "must be a table")
        return value

    def keys(self, table, allowed, key):
        extra = sorted(set(table) - set(allowed))
        if extra:
            self.fail(key + "." + extra[0] if key else extra[0], "unknown key")

    def string(self, value, key, pattern=None, allow_empty=False):
        if not isinstance(value, str) or (not value and not allow_empty):
            self.fail(key, "must be a non-empty string")
        if pattern is not None and not pattern.match(value):
            self.fail(key, "invalid value %r" % value)
        return value

    def number(self, value, key, low, high, integer=False):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (integer and not isinstance(value, int)):
            self.fail(key, "must be %s" % ("an integer" if integer else "a number"))
        if not low <= value <= high:
            self.fail(key, "must be between %s and %s" % (low, high))
        return value

    def boolean(self, value, key):
        if not isinstance(value, bool):
            self.fail(key, "must be true or false")
        return value

    def strings(self, value, key, allow_empty_list=True):
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            self.fail(key, "must be a list of non-empty strings")
        if not value and not allow_empty_list:
            self.fail(key, "must not be empty")
        return list(value)

    def env(self, value, key):
        self.table(value, key)
        for name, item in value.items():
            if not ENV_NAME_RE.match(name):
                self.fail(key + "." + name, "invalid variable name")
            if not isinstance(item, str):
                self.fail(key + "." + name, "must be a string")
        return dict(value)

    def netrc_env(self, value, key):
        """{variable: machine}: the variable is set from the password the netrc holds for the machine."""
        self.table(value, key)
        for name, machine in value.items():
            if not ENV_NAME_RE.match(name):
                self.fail(key + "." + name, "invalid variable name")
            if not isinstance(machine, str) or not MACHINE_RE.match(machine):
                self.fail(key + "." + name, "must be a netrc machine name (a host, e.g. \"git.example.com\")")
        return dict(value)

    def relative(self, value, key):
        self.string(value, key)
        path = Path(value)
        if path.is_absolute() or ".." in path.parts:
            self.fail(key, "must be a relative path inside the tree")
        return value


class Fixture:
    def __init__(self, data):
        self.__dict__.update(data)


class KindProfile:
    """One test kind of one project, fully resolved and validated."""

    image_description = None  # with image_build: the fixed folders of its image (images.Description), once resolved

    def __init__(self, project, kind, file, root, sources, max_snapshot_mib, limits, values):
        self.project = project
        self.kind = kind
        self.file = file
        self.root = root
        self.sources = sources
        self.max_snapshot_mib = max_snapshot_mib
        self.limits = limits
        for key, value in values.items():
            setattr(self, key, value)

    @property
    def uses_broker(self):
        return bool(self.fixture) or self.broker

    def budget_cpu(self):
        """CPUs of the grant: the runner, every fixture, the broker room and the BuildKit daemon."""
        return _budget_cpu(self.__dict__)

    def budget_memory_mib(self):
        return _budget_memory_mib(self.__dict__)


def _budget_cpu(values):
    buildkit = values["buildkit_cpu"] if values["buildkit"] else 0
    return values["cpu"] + sum(f.cpu for f in values["fixture"]) + values["broker_cpu"] + buildkit


def _budget_memory_mib(values):
    buildkit = values["buildkit_memory_mib"] if values["buildkit"] else 0
    return values["memory_mib"] + sum(f.memory_mib for f in values["fixture"]) + values["broker_memory_mib"] + buildkit


def find_profile(project, search_path):
    if not NAME_RE.match(project):
        raise ProgonError("profile", "invalid project name %r" % project)
    tried = []
    for directory in search_path:
        candidate = Path(directory) / (project + ".toml")
        tried.append(str(candidate))
        if candidate.is_file():
            return candidate
    raise ProgonError("profile", "profile %s.toml not found in: %s" % (project, ", ".join(tried) or "(empty search path)"))


def _check_fixture(check, data, key):
    check.table(data, key)
    check.keys(data, FIXTURE_KEYS, key)
    for required in ("name", "image", "cpu", "memory_mib"):
        if required not in data:
            check.fail(key + "." + required, "is required")
    result = {
        "name": check.string(data["name"], key + ".name", NAME_RE),
        "image": check.string(data["image"], key + ".image", IMAGE_RE),
        "cpu": check.number(data["cpu"], key + ".cpu", 0.1, 64),
        "memory_mib": check.number(data["memory_mib"], key + ".memory_mib", 32, 262144, integer=True),
        "env": check.env(data.get("env", {}), key + ".env"),
        "command": check.strings(data.get("command", []), key + ".command"),
        "ready": check.strings(data.get("ready", []), key + ".ready"),
        "ready_timeout_seconds": check.number(data.get("ready_timeout_seconds", 60), key + ".ready_timeout_seconds",
                                              1, 3600, integer=True),
        "pull": check.boolean(data.get("pull", False), key + ".pull"),
        "tmpfs": check.strings(data.get("tmpfs", []), key + ".tmpfs"),
        "aliases": check.strings(data.get("aliases", []), key + ".aliases"),
        "network": data.get("network", "request"),
        "init": [],
    }
    if result["network"] not in FIXTURE_NETWORKS:
        check.fail(key + ".network", "must be one of %s" % ", ".join('"%s"' % n for n in FIXTURE_NETWORKS))
    for index, alias in enumerate(result["aliases"]):
        if not DNS_NAME_RE.match(alias):
            check.fail("%s.aliases[%d]" % (key, index), "must be a DNS name (lower case letters, digits, . _ -)")
    init = data.get("init", [])
    if not isinstance(init, list):
        check.fail(key + ".init", "must be a list of commands")
    for index, step in enumerate(init):
        result["init"].append(check.strings(step, "%s.init[%d]" % (key, index), allow_empty_list=False))
    for index, path in enumerate(result["tmpfs"]):
        if not path.startswith("/") or ":" in path or "," in path:
            check.fail("%s.tmpfs[%d]" % (key, index), "must be an absolute container path")
    return Fixture(result)


def _check_run_values(check, data, key):
    """Validate the run keys present in one table; returns only those present."""
    check.keys(data, RUN_KEYS, key)
    values = {}
    for name, value in data.items():
        path = key + "." + name if key else name
        if name == "adapter":
            values[name] = check.string(value, path, NAME_RE)
        elif name == "image":
            values[name] = check.string(value, path, IMAGE_RE)
        elif name == "image_build":
            values[name] = check.string(value, path, IMAGE_BUILD_RE)
        elif name == "image_build_timeout_seconds":
            values[name] = check.number(value, path, IMAGE_BUILD_TIMEOUT[0], IMAGE_BUILD_TIMEOUT[1], integer=True)
        elif name in ("prepare_image", "nuget_cache", "incremental", "broker", "netrc", "git_history", "internal_network", "port_relay", "host_gateway", "buildkit"):
            values[name] = check.boolean(value, path)
        elif name == "cpu":
            values[name] = check.number(value, path, 0.1, 64)
        elif name == "memory_mib":
            values[name] = check.number(value, path, 128, 262144, integer=True)
        elif name == "broker_cpu":
            values[name] = check.number(value, path, 0, 64)
        elif name == "broker_memory_mib":
            values[name] = check.number(value, path, 0, 262144, integer=True)
        elif name == "buildkit_cpu":
            values[name] = check.number(value, path, 0.1, 64)
        elif name == "buildkit_memory_mib":
            values[name] = check.number(value, path, 256, 262144, integer=True)
        elif name == "disk_gib":
            values[name] = check.number(value, path, 1, 500, integer=True)
        elif name == "network":
            if value not in ("none", "grant"):
                check.fail(path, "must be \"none\" or \"grant\"")
            values[name] = value
        elif name == "timeout_seconds":
            values[name] = check.number(value, path, 60, 86400, integer=True)
        elif name == "test_timeout_seconds":
            values[name] = check.number(value, path, 1, 86400, integer=True)
        elif name == "stall_timeout_seconds":
            values[name] = check.number(value, path, 0, 86400, integer=True)
            if 0 < values[name] < 60:
                check.fail(path, "must be 0 (off) or at least 60")
        elif name == "quota_wait_seconds":
            values[name] = check.number(value, path, 0, 86400, integer=True)
        elif name == "progress_interval_seconds":
            values[name] = check.number(value, path, 1, 30, integer=True)
        elif name == "pids_limit":
            values[name] = check.number(value, path, 32, 2048, integer=True)
        elif name == "workdir":
            # one spelling of the directory for every path made from it (the runner's cd, the adapters' export
            # patterns, target paths, files): `./app`, `app/` and `app//x` are `app` and `app/x`, `./` is `.`; the
            # text as written stays the run's context (plan.json), which accepted mutants' digests are made of, so
            # an entry accepted before this keeps matching
            written = check.relative(value, path) if value != "." else "."
            values[name] = "/".join(p for p in written.split("/") if p not in ("", ".")) or "."
            values["workdir_as_written"] = written
        elif name == "env":
            values[name] = check.env(value, path)
        elif name == "runner_alias":
            values[name] = check.string(value, path, ALIAS_RE)
        elif name == "broker_refusal":
            if value not in BROKER_REFUSAL_MODES:
                check.fail(path, "must be \"report\" or \"fail\"")
            values[name] = value
        elif name == "skipped":
            if value not in ("warn", "fail"):
                check.fail(path, "must be \"warn\" or \"fail\"")
            values[name] = value
        elif name in ("prepare", "image_setup", "skipped_allow", "ignore_tests", "files"):
            values[name] = check.strings(value, path)
        elif name == "netrc_env":
            values[name] = check.netrc_env(value, path)
        elif name in ("options", "selection"):
            values[name] = dict(check.table(value, path))
        elif name == "fixture":
            if not isinstance(value, list):
                check.fail(path, "must be an array of tables ([[...fixture]])")
            fixtures = [_check_fixture(check, item, "%s[%d]" % (path, i)) for i, item in enumerate(value)]
            names = [f.name for f in fixtures]
            if len(set(names)) != len(names):
                check.fail(path, "fixture names must be unique")
            values[name] = fixtures
    return values


def load_profile(file, kind):
    """Load `file` and resolve `kind` into a KindProfile. No VM is contacted."""
    file = Path(file).resolve()
    check = _Checker(file)
    from .cli import COMMANDS  # local import: the command line imports this module
    if file.stem in COMMANDS:
        raise ProgonError("profile", "%s: the project name %r is a progon command, so `progon %s <kind>` cannot "
                                     "run it: rename the profile" % (file, file.stem, file.stem))
    try:
        with open(file, "rb") as handle:
            data = tomllib.load(handle)
    except OSError as exc:
        raise ProgonError("profile", "%s: cannot read: %s" % (file, exc.strerror)) from None
    except tomllib.TOMLDecodeError as exc:
        raise ProgonError("profile", "%s: invalid TOML: %s" % (file, exc)) from None
    check.keys(data, TOP_KEYS, "")
    if data.get("schema") != 1:
        check.fail("schema", "must be 1")
    root = (file.parent / check.string(data.get("root", "."), "root")).resolve()

    sources = []
    raw_sources = data.get("source", [{"repo": "."}])
    if not isinstance(raw_sources, list) or not raw_sources:
        check.fail("source", "must be a non-empty array of tables ([[source]])")
    dests = set()
    for index, item in enumerate(raw_sources):
        key = "source[%d]" % index
        check.table(item, key)
        check.keys(item, SOURCE_KEYS, key)
        repo = check.string(item.get("repo", "."), key + ".repo")
        dest = item.get("dest", ".")
        if dest != ".":
            check.relative(dest, key + ".dest")
        destination = Path(dest)
        if destination in dests:
            check.fail(key + ".dest", "duplicate destination %r" % dest)
        dests.add(destination)
        excludes = check.strings(item.get("exclude", []), key + ".exclude")
        source = {"repo": (root / repo).resolve(), "dest": dest, "exclude": excludes}
        sources.append(source)
    owner = _registry().prepared_owner(file, file.stem, sources)
    for source in sources:
        reserved = reserved_paths(file.parent, source["repo"])
        if owner != os.fspath(file):
            # a temporary profile in no working tree: its registry is the repository's (registry.prepared_owner)
            found = _registry().reserved(os.path.dirname(owner), source["repo"])
            reserved = sorted(set(reserved) | {found}) if found and "." not in reserved else reserved
        if reserved:
            source["reserved"] = reserved  # progon's own directories: never in a snapshot nor a diff

    snapshot = check.table(data.get("snapshot", {}), "snapshot")
    check.keys(snapshot, {"max_mib"}, "snapshot")
    max_mib = check.number(snapshot.get("max_mib", 256), "snapshot.max_mib", 1, 4096, integer=True)

    limits_table = check.table(data.get("limits", {}), "limits")
    check.keys(limits_table, LIMIT_KEYS, "limits")
    limits = {
        "max_cpu": check.number(limits_table.get("max_cpu", 8), "limits.max_cpu", 0.1, 64),
        "max_memory_mib": check.number(limits_table.get("max_memory_mib", 16384), "limits.max_memory_mib",
                                       128, 262144, integer=True),
        "max_timeout_seconds": check.number(limits_table.get("max_timeout_seconds", 7200),
                                            "limits.max_timeout_seconds", 60, 86400, integer=True),
        "max_test_timeout_seconds": check.number(limits_table.get("max_test_timeout_seconds", 3600),
                                                 "limits.max_test_timeout_seconds", 1, 86400, integer=True),
    }

    defaults = _check_run_values(check, check.table(data.get("defaults", {}), "defaults"), "defaults")
    kinds = check.table(data.get("kind", {}), "kind")
    if kind not in kinds:
        available = ", ".join(sorted(kinds)) or "none"
        raise ProgonError("profile", "%s: kind %r is not declared (available: %s)" % (file, kind, available))
    if not NAME_RE.match(kind):
        check.fail("kind." + kind, "invalid kind name")
    own = _check_run_values(check, check.table(kinds[kind], "kind." + kind), "kind." + kind)

    values = {key: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
              for key, v in RUN_KEYS.items()}
    _resolve_image(check, kind, defaults, own)
    values.update(defaults)
    values.setdefault("workdir_as_written", values["workdir"])
    for key, value in own.items():
        if key in ("env", "netrc_env"):
            values[key] = dict(values[key], **value)
        else:
            values[key] = value
    where = "kind.%s" % kind
    if not values["adapter"]:
        check.fail(where + ".adapter", "is required (here or in [defaults])")
    if not values["image"] and not values["image_build"]:
        check.fail(where + ".image", "is required, or image_build (here or in [defaults])")
    if values["image_build"]:
        for key, refused, reason in (
                ("image_setup", bool(values["image_setup"]), "builds on a pulled image: with image_build, put "
                                                             "these steps in the image's Dockerfile"),
                ("prepare_image", values["prepare_image"] is False, "is about a pulled image: an image_build image is "
                                                                   "always the one its stage built")):
            if refused:
                source = where if key in own else "defaults"
                check.fail(source + "." + key, "%s (image_build of %s)" % (
                    reason, where if "image_build" in own else "[defaults]"))
    if values["test_timeout_seconds"] >= values["timeout_seconds"]:
        check.fail(where + ".test_timeout_seconds", "must be lower than timeout_seconds")
    if (values["broker_cpu"] or values["broker_memory_mib"]) and not (values["broker"] or values["fixture"]):
        check.fail(where + ".broker_cpu", "broker room needs the broker: set broker = true or declare a fixture")
    if values["skipped_allow"] and values["skipped"] != "fail":
        check.fail(where + ".skipped_allow", "lists the tests that may skip when skipped = \"fail\"")
    if values["internal_network"] and not (values["broker"] or values["fixture"]):
        check.fail(where + ".internal_network", "creates a network through the request's Docker broker: set broker = true "
                                                "or declare a fixture")
    for index, fixture in enumerate(values["fixture"]):
        if fixture.network != "request" and not values["internal_network"]:
            check.fail("%s.fixture[%d].network" % (where, index), "\"%s\" needs internal_network = true" % fixture.network)
    if values["buildkit"] and not (values["broker"] or values["fixture"]):
        check.fail(where + ".buildkit", "the BuildKit daemon serves `docker buildx` of the request's Docker broker: "
                                        "set broker = true (or declare a fixture)")
    if ("broker_refusal" in own or "broker_refusal" in defaults) and not (values["broker"] or values["fixture"]):
        check.fail(where + ".broker_refusal", "is about refusals of the request's Docker broker: set broker = true "
                                              "(or declare a fixture)")
    for key in ("buildkit_cpu", "buildkit_memory_mib"):
        if (key in own or key in defaults) and not values["buildkit"]:
            check.fail(where + "." + key, "is the room of the BuildKit daemon: set buildkit = true")
    for key in ("port_relay", "host_gateway"):
        if values[key] and not values["broker"]:
            check.fail(where + "." + key, "needs broker = true (it serves the containers the run starts through the broker)")
    if values["runner_alias"] and not (values["network"] == "grant" or values["fixture"] or values["broker"]):
        check.fail(where + ".runner_alias", "is a name in the request network: set network = \"grant\" or use the broker")
    if values["netrc_env"] and not values["netrc"]:
        check.fail(where + ".netrc_env", "takes passwords from the netrc: set netrc = true")
    if values["image_setup"] and not values["prepare_image"]:
        check.fail(where + ".image_setup", "builds on the pulled image: drop prepare_image = false")
    if values["netrc"] and "HOME" in values["env"]:
        check.fail(where + ".env.HOME", "netrc = true needs the HOME progon-server gives the runner (the netrc is "
                                        "$HOME/.netrc); do not set HOME")
    for table in ("env", "netrc_env"):
        for name in SERVER_ENV + (BUILDKIT_ENV if values["buildkit"] else ()):
            if name in values[table]:
                check.fail("%s.%s.%s" % (where, table, name), "is set by progon-server for every run; do not set it")
        for name in values[table]:
            if runner_variable(name):
                check.fail("%s.%s.%s" % (where, table, name), "is a variable of progon's runner script (%s and "
                           "%s): choose another name" % (", ".join(RUNNER_VARIABLES),
                                                          ", ".join(p + "*" for p in RUNNER_PREFIXES)))
    files.check_patterns(values["files"], values["workdir"],
                         lambda index, msg: check.fail(where + ".files" + ("" if index is None else "[%d]" % index), msg))
    _check_within_limits(check, where, values, limits)

    project = file.stem
    profile = KindProfile(project, kind, file, root, sources, max_mib, limits, values)
    profile.registry_profile = owner  # the profile whose registry the run's accepting uses (registry.prepared_owner)
    from .adapters import get_adapter  # local import: adapters import this module's errors only
    adapter = get_adapter(profile.adapter, file)
    profile.options = adapter.validate_options(profile.options, lambda key, msg: check.fail(where + ".options." + key, msg))
    profile.selection = adapter.validate_selection(profile.selection,
                                                   lambda key, msg: check.fail(where + ".selection." + key, msg))
    if adapter.fence_wrapper(profile) and not profile.uses_broker:
        check.fail(where + ".options.wrapper", "is supervised by the end-of-run fence of the request's Docker broker: "
                                               "set broker = true (or declare a fixture)")
    return profile


def _resolve_image(check, kind, defaults, own):
    """In place on the two tables: a kind's `image_build` replaces an inherited `image` and the reverse; both in
    one table conflict; `image_build_timeout_seconds` goes with the `image_build` it is inherited with, and dropped
    when the kind's `image` replaces that one; one with no `image_build` to apply to is refused."""
    for table, values in (("defaults", defaults), ("kind." + kind, own)):
        if "image" in values and "image_build" in values:
            check.fail(table + ".image_build", "and image are both set here: a kind runs in one of them")
    if "image_build" in own:
        defaults.pop("image", None)
    elif "image" in own:
        defaults.pop("image_build", None)
        defaults.pop("image_build_timeout_seconds", None)
    if "image_build" in own or "image_build" in defaults:
        return
    for table, values in (("kind." + kind, own), ("defaults", defaults)):
        if "image_build_timeout_seconds" in values:
            check.fail(table + ".image_build_timeout_seconds", "is the time limit of image_build: set image_build")


def _check_within_limits(check, where, values, limits):
    total_cpu = _budget_cpu(values)
    if total_cpu > limits["max_cpu"]:
        check.fail(where + ".cpu", "runner, fixtures and broker room (%s) exceed limits.max_cpu (%s)"
                   % (total_cpu, limits["max_cpu"]))
    total_memory = _budget_memory_mib(values)
    if total_memory > limits["max_memory_mib"]:
        check.fail(where + ".memory_mib", "runner, fixtures and broker room (%s) exceed limits.max_memory_mib (%s)"
                   % (total_memory, limits["max_memory_mib"]))
    if values["timeout_seconds"] > limits["max_timeout_seconds"]:
        check.fail(where + ".timeout_seconds", "exceeds limits.max_timeout_seconds")
    if values["test_timeout_seconds"] > limits["max_test_timeout_seconds"]:
        check.fail(where + ".test_timeout_seconds", "exceeds limits.max_test_timeout_seconds")


def apply_overrides(profile, cpu=None, memory_mib=None, timeout_seconds=None, test_timeout_seconds=None,
                    quota_wait_seconds=None):
    """Apply command-line overrides, validated against the profile's limits."""
    def fail(flag, message):
        raise ProgonError("profile", "%s: %s (profile %s)" % (flag, message, profile.file))

    if cpu is not None:
        if not math.isfinite(cpu) or cpu < MIN_CPU:
            # The request carries the CPU to three decimals (orchestrate.build_spec): less would be sent as 0.
            fail("--cpu", "must be a positive number of at least %g" % MIN_CPU)
        profile.cpu = cpu
    if memory_mib is not None:
        if memory_mib < 128:
            fail("--memory-mib", "must be at least 128")
        profile.memory_mib = memory_mib
    if timeout_seconds is not None:
        if not 60 <= timeout_seconds <= profile.limits["max_timeout_seconds"]:
            fail("--timeout", "must be between 60 and limits.max_timeout_seconds=%d" % profile.limits["max_timeout_seconds"])
        profile.timeout_seconds = timeout_seconds
    if test_timeout_seconds is not None:
        if not 1 <= test_timeout_seconds <= profile.limits["max_test_timeout_seconds"]:
            fail("--test-timeout", "must be between 1 and limits.max_test_timeout_seconds=%d"
                 % profile.limits["max_test_timeout_seconds"])
        profile.test_timeout_seconds = test_timeout_seconds
    if quota_wait_seconds is not None:
        if not 0 <= quota_wait_seconds <= 86400:
            fail("--quota-wait", "must be between 0 and 86400")
        profile.quota_wait_seconds = quota_wait_seconds
    if profile.test_timeout_seconds >= profile.timeout_seconds:
        fail("--test-timeout", "must be lower than the run timeout (%d s)" % profile.timeout_seconds)
    total_cpu = profile.budget_cpu()
    if total_cpu > profile.limits["max_cpu"]:
        fail("--cpu", "runner, fixtures and broker room (%s) exceed limits.max_cpu=%s"
             % (total_cpu, profile.limits["max_cpu"]))
    total_memory = profile.budget_memory_mib()
    if total_memory > profile.limits["max_memory_mib"]:
        fail("--memory-mib", "runner, fixtures and broker room (%s) exceed limits.max_memory_mib=%s"
             % (total_memory, profile.limits["max_memory_mib"]))
    return profile


def _registry():
    from . import registry  # local import: registry reads modules that read this one
    return registry
