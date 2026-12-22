"""User configuration: where the VMs are and where progon keeps its state.

Nothing about a site is built in. VM addresses, the progon-server root on the
VMs and the run owner come from a config file or from the environment.
"""

import getpass
import hashlib
import os
import re
import socket
import tomllib
from pathlib import Path

from .errors import ProgonError

ENV_PREFIX = "PROGON_"
# progon-server takes a secret of at most this size (`secret --kind netrc`).
NETRC_MAX_BYTES = 64 * 1024

# The session identity of the agent CLIs progon recognises: (label in the owner, environment variable). Each value is
# one per session of that CLI; per-command variables and session tokens are not identities.
IDENTITY_VARIABLES = (("claude", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_THREAD_ID"),
                      ("grok", "GROK_SESSION_ID"), ("kimi", "KIMI_CODE_SESSION_ID"))
IDENTITY_LABELS = frozenset(label for label, _ in IDENTITY_VARIABLES)
# A value of an identity variable that progon takes: none of the separators `/`, `,` and `=` of the owner.
IDENTITY_VALUE_MAX = 64
IDENTITY_VALUE = re.compile(r"[A-Za-z0-9_.:-]{1,%d}" % IDENTITY_VALUE_MAX)
OWNER_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The variables progon sets itself (PROGON_OWNER_WARNED, PROGON_AUTO_UPDATED) start so: run.owner_env names none.
OWN_PREFIX = "PROGON_"
# progon-server takes an owner of at most this many characters (code points).
OWNER_MAX = 128
FINGERPRINT_LENGTH = 32
NO_OWNER = "cannot determine the run owner: set PROGON_OWNER or run.owner"


LOCAL_CONFIG = Path(".progon") / "config.local.toml"
NO_HOME = ("cannot determine the home directory (no HOME, and the uid has no passwd entry): set HOME, or set "
           "PROGON_CONFIG and PROGON_HOME to absolute paths")


def _home():
    """The home directory; a configuration error when there is none (pathlib raises RuntimeError)."""
    try:
        return Path.home()
    except (RuntimeError, KeyError):
        raise ProgonError("config", NO_HOME) from None


def _expand(path):
    """`path` with a leading `~` expanded; a configuration error when the home directory is unknown."""
    try:
        return Path(path).expanduser()
    except (RuntimeError, KeyError):
        raise ProgonError("config", "%s: %s" % (path, NO_HOME)) from None


def _absolute(path):
    """`path` with `~` expanded and made absolute against the current directory, once, as the config is loaded: a
    background run and every part of a split run work from their run directory, where a relative path names
    another file."""
    return Path.cwd() / _expand(path)


def default_config_path():
    """The config file: $PROGON_CONFIG, else ./.progon/config.local.toml if it exists, else the user config.

    The local file lives in the workspace next to the profiles, so it survives a
    rebuild of a container whose home directory is lost. It is meant to be
    git-ignored: it holds site data such as VM addresses.
    """
    explicit = os.environ.get("PROGON_CONFIG")
    if explicit:
        return _absolute(explicit)
    local = Path.cwd() / LOCAL_CONFIG
    if local.is_file():
        return local
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(_home(), ".config")
    return Path(base) / "progon" / "config.toml"


def default_home():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(_home(), ".cache")
    return _absolute(Path(base) / "progon")


def user_at_host():
    """`<user>@<hostname>`, the owner's base without PROGON_OWNER and run.owner.

    The user name comes from the environment or the password database; a container whose uid has no entry and no
    USER or LOGNAME has none, which is a configuration error (getpass raises KeyError before Python 3.13, OSError
    since).
    """
    try:
        user = getpass.getuser()
    except (KeyError, OSError):
        raise ProgonError("config", NO_OWNER) from None
    return "%s@%s" % (user, socket.gethostname())


def _owner_fault(owner):
    """Why `owner` cannot go to progon-server, or None: it must be 1..128 code points without a control character
    (C0 or DEL), encode as UTF-8 (a string from the environment carries undecodable bytes as surrogates) and not
    start with `-` (the server's argument parser would take most such values for an option)."""
    if not owner:
        return "is empty"
    if len(owner) > OWNER_MAX:
        return "is longer than %d characters" % OWNER_MAX
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in owner):
        return "contains a control character"
    try:
        owner.encode("utf-8")
    except UnicodeEncodeError:
        return "is not valid UTF-8"
    if owner.startswith("-"):
        return "starts with '-'"
    return None


def _usable(owner, where):
    fault = _owner_fault(owner)
    if fault:
        raise ProgonError("config", "the run owner from %s %s; see `progon help configuration`" % (where, fault))
    return owner


def _identity_fault(value):
    if len(value) > IDENTITY_VALUE_MAX:
        return "its value is longer than %d characters" % IDENTITY_VALUE_MAX
    return "its value has a character outside [A-Za-z0-9_.:-]"


def compose_owner(explicit, run_owner, source, owner_env, base=user_at_host, environ=None):
    """The grant owner and the identity variables that were left out of it, as `(owner, [(name, reason), ...])`.

    The first source that is set is taken: `explicit` (PROGON_OWNER) as it is, without any identity; else the base
    (`run_owner`, from the config file `source`, or `base()`, `<user>@<hostname>`) followed by `/` and the
    `label=value` pairs of every identity variable set: the recognised agent CLIs, then the names in `owner_env`;
    each name counts once, at its first place. The source taken must be usable by progon-server, else this is a
    configuration error naming the source, never its value; a source not taken is not looked at. An identity
    variable is read only when the owner is built from a base, from `environ` (os.environ as it is now when None);
    an empty one is left out silently, one whose value is not 1..64 characters of `[A-Za-z0-9_.:-]` is left out and
    returned with the reason, never with its value. When `base/pairs` is longer than 128 characters the pairs give
    way to `id-` and the first 32 hex digits of the SHA-256 of that whole text, and the base is cut at its end to fit.
    """
    if explicit:
        return _usable(explicit, "PROGON_OWNER"), []
    if run_owner:
        owner = _usable(run_owner, "run.owner in %s" % source)
    else:
        owner = _usable(base(), "<user>@<hostname>")
    if environ is None:
        environ = os.environ
    pairs, left_out, seen = [], [], set()
    for label, name in IDENTITY_VARIABLES + tuple((name, name) for name in owner_env):
        if name in seen:
            continue
        seen.add(name)
        value = environ.get(name)
        if not value:
            continue
        if IDENTITY_VALUE.fullmatch(value):
            pairs.append("%s=%s" % (label, value))
        else:
            left_out.append((name, _identity_fault(value)))
    if not pairs:
        return owner, left_out
    readable = "%s/%s" % (owner, ",".join(pairs))
    if len(readable) <= OWNER_MAX:
        return readable, left_out
    fingerprint = "/id-" + hashlib.sha256(readable.encode("utf-8")).hexdigest()[:FINGERPRINT_LENGTH]
    return owner[:OWNER_MAX - len(fingerprint)] + fingerprint, left_out


# The run cache's retention (progon.retention, client/docs/configuration.md "Run cache"): whole days, run.keep_days
# and run.keep_results_days or PROGON_KEEP_DAYS and PROGON_KEEP_RESULTS_DAYS.
KEEP_DAYS = 14
KEEP_RESULTS_DAYS = 2


def _days(env_name, section, key, default, source):
    """A retention setting in whole days, at least 1: the environment variable wins over the file's key."""
    text = os.environ.get(env_name)
    if text:
        if not text.isdigit() or not text.isascii() or int(text) < 1:
            raise ProgonError("config", "%s must be a whole number of days, at least 1, not %r" % (env_name, text[:40]))
        return int(text)
    if key not in section:
        return default
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ProgonError("config", "%s: run.%s must be a whole number of days, at least 1" % (source, key))
    return value


def owner_base(explicit, run_owner, source, base=user_at_host):
    """The owner's base (protocol §3 `report`, `stats`): PROGON_OWNER as it is; else run.owner from the config file
    `source`; else `<user>@<hostname>`. Never a session suffix: the grants of every session of the base are the
    caller's. The source taken must be usable as an owner, as for `compose_owner`."""
    if explicit:
        return _usable(explicit, "PROGON_OWNER")
    if run_owner:
        return _usable(run_owner, "run.owner in %s" % source)
    return _usable(base(), "<user>@<hostname>")


class Config:
    def __init__(self, hosts, root, env_script, owner, home, profile_path, notify_command, source, netrc_file=None, *,
                 run_owner=None, owner_env=(), keep_days=KEEP_DAYS, keep_results_days=KEEP_RESULTS_DAYS,
                 configured_root=None):
        self.hosts = hosts
        self.root = root
        self.configured_root = configured_root  # vm.root before PROGON_VM_ROOT wins
        self.env_script = env_script
        self._explicit_owner = owner  # PROGON_OWNER
        self._run_owner = run_owner
        self.owner_env = list(owner_env)
        self._composed = None
        self._base = None
        self.home = home
        self.profile_path = profile_path
        self.notify_command = notify_command
        self.source = source
        self.netrc_file = netrc_file
        self.keep_days = keep_days  # how long a run's directory stays in the run cache (progon.retention)
        self.keep_results_days = keep_results_days  # how long its raw results stay

    def _compose(self):
        if self._composed is None:
            self._composed = compose_owner(self._explicit_owner, self._run_owner, self.source, self.owner_env)
        return self._composed

    @property
    def owner(self):
        """The grant owner (`compose_owner`), needed only by a run's request: worked out at the first use and kept
        for this process, so every part a command prepares gets the same one."""
        return self._compose()[0]

    @property
    def owner_base(self):
        """The owner's base (`owner_base`): worked out at the first use and kept for this process."""
        if self._base is None:
            self._base = owner_base(self._explicit_owner, self._run_owner, self.source)
        return self._base

    @property
    def owner_warnings(self):
        """The identity variables left out of the owner, `[(name, reason), ...]`: for the run command to print."""
        return self._compose()[1]

    def require_vm(self):
        """VM settings are needed only once a run contacts a VM."""
        missing = []
        if not self.hosts:
            missing.append("vm.hosts (or PROGON_VM_HOSTS)")
        if not self.root:
            missing.append("vm.root (or PROGON_VM_ROOT)")
        if missing:
            raise ProgonError("config", "not configured: %s; see `progon help configuration`" % ", ".join(missing))

    def require_netrc(self):
        """The absolute path of the netrc file a kind with `netrc = true` sends; checked before any VM contact.

        Only the path is ever recorded; the content is read when the run sends it (`read_netrc`).
        """
        if not self.netrc_file:
            raise ProgonError("config", "the kind needs credentials (netrc = true) but run.netrc_file (or "
                                        "PROGON_NETRC_FILE) is not set: point it at a netrc file on this machine; see "
                                        "`progon help configuration`")
        read_netrc(self.netrc_file)
        return self.netrc_file

    def child_environment(self, environ):
        """`environ` for a progon started from a run directory (a background supervisor): the config file and the
        paths this config resolved, as absolute values in the variables that win over the file. The file's own
        relative paths would resolve against the run directory there."""
        env = dict(environ)
        if self.source != "environment":
            env["PROGON_CONFIG"] = self.source
        absolute = {"PROGON_HOME": str(self.home), "PROGON_ENV_SCRIPT": self.env_script,
                    # A lone separator is an empty path that still wins over the file's.
                    "PROGON_PROFILE_PATH": os.pathsep.join(str(p) for p in self.profile_path) or os.pathsep,
                    "PROGON_NETRC_FILE": self.netrc_file}
        for name, value in absolute.items():
            if value:
                env[name] = value
            else:
                env.pop(name, None)  # unset here too: an empty variable does not win over the file
        return env

    @property
    def runs_dir(self):
        return self.home / "runs"

    @property
    def groups_dir(self):
        return self.home / "groups"


def read_netrc(path):
    """The bytes of the netrc file at `path`; a configuration error names the path, never the content."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(NETRC_MAX_BYTES + 1)
    except OSError as exc:
        raise ProgonError("config", "run.netrc_file %s cannot be read: %s" % (path, exc.strerror or exc)) from None
    if not data.strip():
        raise ProgonError("config", "run.netrc_file %s is empty" % path)
    if len(data) > NETRC_MAX_BYTES:
        raise ProgonError("config", "run.netrc_file %s is larger than %d KiB" % (path, NETRC_MAX_BYTES // 1024))
    return data


def _string_list(value, key, source):
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ProgonError("config", "%s: %s must be a list of non-empty strings" % (source, key))
    return value


def _owner_env(value, source):
    """`run.owner_env`: a list, possibly empty, of environment variable names, none of them the label of a recognised
    agent CLI (labels are compared exactly) and none starting with `PROGON_` (compared exactly too)."""
    if not isinstance(value, list) or not all(isinstance(v, str) and OWNER_ENV_NAME.fullmatch(v) for v in value):
        raise ProgonError("config", "%s: run.owner_env must be a list of environment variable names "
                                    "([A-Za-z_][A-Za-z0-9_]*)" % source)
    taken = sorted(IDENTITY_LABELS.intersection(value))
    if taken:
        raise ProgonError("config", "%s: run.owner_env names %s, the label of a recognised agent CLI in the owner"
                          % (source, ", ".join(taken)))
    own = sorted({name for name in value if name.startswith(OWN_PREFIX)})
    if own:
        raise ProgonError("config", "%s: run.owner_env names %s; names starting with %s are progon's own"
                          % (source, ", ".join(own), OWN_PREFIX))
    return value


def load_config(path=None):
    path = _absolute(path) if path else default_config_path()
    data = {}
    source = "environment"
    if path.is_file():
        try:
            with open(path, "rb") as handle:
                data = tomllib.load(handle)
        except tomllib.TOMLDecodeError as exc:
            raise ProgonError("config", "%s: invalid TOML: %s" % (path, exc)) from None
        source = str(path)
    unknown = set(data) - {"vm", "run"}
    if unknown:
        raise ProgonError("config", "%s: unknown section(s): %s" % (source, ", ".join(sorted(unknown))))
    vm = data.get("vm", {})
    run = data.get("run", {})
    for name, section in (("vm", vm), ("run", run)):
        if not isinstance(section, dict):
            raise ProgonError("config", "%s: [%s] must be a table" % (source, name))
    for name, section, keys in (("vm", vm, ("env_script",)), ("run", run, ("home",))):
        for key in keys:
            if key in section and (not isinstance(section[key], str) or not section[key]):
                raise ProgonError("config", "%s: %s.%s must be a non-empty string" % (source, name, key))
    if "owner" in run and not isinstance(run["owner"], str):  # an empty string is no owner: the default is taken
        raise ProgonError("config", "%s: run.owner must be a string" % source)
    for section, allowed in ((vm, {"hosts", "root", "env_script"}),
                             (run, {"owner", "owner_env", "home", "profile_path", "notify_command", "netrc_file",
                                    "keep_days", "keep_results_days"})):
        extra = set(section) - allowed
        if extra:
            raise ProgonError("config", "%s: unknown key(s): %s" % (source, ", ".join(sorted(extra))))

    hosts = vm.get("hosts", [])
    if hosts:
        hosts = _string_list(hosts, "vm.hosts", source)
    if os.environ.get("PROGON_VM_HOSTS"):
        hosts = [h.strip() for h in os.environ["PROGON_VM_HOSTS"].split(",") if h.strip()]
    root = os.environ.get("PROGON_VM_ROOT") or vm.get("root")
    if root is not None and (not isinstance(root, str) or not root.startswith("/")):
        raise ProgonError("config", "%s: vm.root must be an absolute path on the VMs" % source)
    env_script = os.environ.get("PROGON_ENV_SCRIPT") or vm.get("env_script")
    if env_script:
        env_script = str(_absolute(env_script))
    explicit_owner = os.environ.get("PROGON_OWNER") or None  # the owner itself is worked out by Config.owner
    owner_env = _owner_env(run.get("owner_env", []), source)
    home = os.environ.get("PROGON_HOME") or run.get("home")
    home = _absolute(home) if home else default_home()
    profile_path = run.get("profile_path", [])
    if profile_path:
        profile_path = _string_list(profile_path, "run.profile_path", source)
    if os.environ.get("PROGON_PROFILE_PATH"):
        profile_path = [p for p in os.environ["PROGON_PROFILE_PATH"].split(os.pathsep) if p]
    profile_path = [_absolute(p) for p in profile_path]
    notify = run.get("notify_command")
    if notify is not None:
        notify = _string_list(notify, "run.notify_command", source)
    netrc_file = os.environ.get("PROGON_NETRC_FILE") or run.get("netrc_file")
    if netrc_file is not None and (not isinstance(netrc_file, str) or not netrc_file):
        raise ProgonError("config", "%s: run.netrc_file must be a path" % source)
    if netrc_file:
        netrc_file = str(_absolute(netrc_file).resolve())
    keep_days = _days("PROGON_KEEP_DAYS", run, "keep_days", KEEP_DAYS, source)
    keep_results_days = _days("PROGON_KEEP_RESULTS_DAYS", run, "keep_results_days", KEEP_RESULTS_DAYS, source)
    return Config(hosts, root, env_script, explicit_owner, home, profile_path, notify, source, netrc_file,
                  run_owner=run.get("owner") or None, owner_env=owner_env, keep_days=keep_days,
                  keep_results_days=keep_results_days, configured_root=vm.get("root"))
