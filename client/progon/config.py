"""User configuration: where the VMs are and where progon keeps its state.

Nothing about a site is built in. VM addresses, the progon-server root on the
VMs and the run owner come from a config file or from the environment.
"""

import getpass
import os
import socket
import tomllib
from pathlib import Path

from .errors import ProgonError

ENV_PREFIX = "PROGON_"
# progon-server takes a secret of at most this size (`secret --kind netrc`).
NETRC_MAX_BYTES = 64 * 1024


LOCAL_CONFIG = Path(".progon") / "config.local.toml"


def default_config_path():
    """The config file: $PROGON_CONFIG, else ./.progon/config.local.toml if it exists, else the user config.

    The local file lives in the workspace next to the profiles, so it survives a
    rebuild of a container whose home directory is lost. It is meant to be
    git-ignored: it holds site data such as VM addresses.
    """
    explicit = os.environ.get("PROGON_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    local = Path.cwd() / LOCAL_CONFIG
    if local.is_file():
        return local
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(Path.home(), ".config")
    return Path(base) / "progon" / "config.toml"


def default_home():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(Path.home(), ".cache")
    return Path(base) / "progon"


class Config:
    def __init__(self, hosts, root, env_script, owner, home, profile_path, notify_command, source, netrc_file=None):
        self.hosts = hosts
        self.root = root
        self.env_script = env_script
        self.owner = owner
        self.home = home
        self.profile_path = profile_path
        self.notify_command = notify_command
        self.source = source
        self.netrc_file = netrc_file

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


def load_config(path=None):
    path = Path(path) if path else default_config_path()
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
    for section, allowed in ((vm, {"hosts", "root", "env_script"}),
                             (run, {"owner", "home", "profile_path", "notify_command", "netrc_file"})):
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
        env_script = str(Path(env_script).expanduser())
    owner = os.environ.get("PROGON_OWNER") or run.get("owner")
    if not owner:
        owner = "%s@%s" % (getpass.getuser(), socket.gethostname())
    home = os.environ.get("PROGON_HOME") or run.get("home")
    home = Path(home).expanduser() if home else default_home()
    profile_path = run.get("profile_path", [])
    if profile_path:
        profile_path = _string_list(profile_path, "run.profile_path", source)
    if os.environ.get("PROGON_PROFILE_PATH"):
        profile_path = [p for p in os.environ["PROGON_PROFILE_PATH"].split(os.pathsep) if p]
    profile_path = [Path(p).expanduser() for p in profile_path]
    notify = run.get("notify_command")
    if notify is not None:
        notify = _string_list(notify, "run.notify_command", source)
    netrc_file = os.environ.get("PROGON_NETRC_FILE") or run.get("netrc_file")
    if netrc_file is not None and (not isinstance(netrc_file, str) or not netrc_file):
        raise ProgonError("config", "%s: run.netrc_file must be a path" % source)
    if netrc_file:
        netrc_file = str((Path.cwd() / Path(netrc_file).expanduser()).resolve())
    return Config(hosts, root, env_script, owner, home, profile_path, notify, source, netrc_file)
