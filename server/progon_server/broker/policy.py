"""Request policy of the per-grant Docker broker.

Every request is routed through an allow-list. Anything not listed is refused with
`unsupported_endpoint`. Objects are owned by label (`progon.grant`, `progon.owner`);
foreign objects look absent. Callers see their own names; the daemon sees
`pg-<12 hex of gid>-<name>`. Container create is rewritten by the create policy and the
sum of CPU/memory caps over the grant's labelled containers (and held build
reservations) must stay within the grant.
"""

import base64
import collections
import contextlib
import copy
import http.client
import ipaddress
import json
import logging
import math
import os
import posixpath
import re
import secrets
import stat
import subprocess
import tarfile
import threading
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

from progon_server import dockerfile, imageid, imageload, imagestore, preparation, store
from progon_server.broker import fence, gateway
from progon_server.admission import directory_bytes
from progon_server.broker.context import (
    CONTAINER_SOCKET,
    CONTAINER_TOOLS,
    CONTAINER_WORKDIR,
    GRANT_LABEL,
    HIDDEN_ROLES,
    OWNER_LABEL,
    BIND_VOLUMES,
    ROLE_LABEL,
    WORKDIR_ROLE,
    Grant,
    grant_network_name,
    image_namespace,
    load_grant_record,
    record_event,
    socket_path,
    tools_dir,
    workdir,
)
from progon_server.broker.docker_api import DockerError, SocketWatch, error_message, quote, with_query
from progon_server.broker.errors import (
    EXIT_CAPACITY,
    EXIT_INFRASTRUCTURE,
    EXIT_OWNERSHIP,
    EXIT_STATE,
    EXIT_USAGE,
    BrokerError,
    not_found,
)

MIB = 1024 * 1024
DEFAULT_CPU = 1.0
DEFAULT_MEMORY = 512 * MIB
MIN_MEMORY = 6 * MIB
DEFAULT_SHM = 64 * MIB
DEFAULT_PIDS = 256
PIDS_RANGE = (32, 2048)
# A container of the grant has at most these capabilities, less what its request drops, plus the extras it may add.
BASE_CAPS = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID")
ROOT_EXTRA_CAPS = {"SYS_CHROOT", "SYS_PTRACE"}
# The daemon's base set, which it narrows by CapDrop and widens by CapAdd (moby daemon/pkg/oci/caps/defaults.go,
# `DefaultCapabilities`; built in, not a daemon setting). The broker drops from it what a container may not have,
# so a container that asks for nothing has an empty CapAdd.
DAEMON_DEFAULT_CAPS = ("CHOWN", "DAC_OVERRIDE", "FSETID", "FOWNER", "MKNOD", "NET_RAW", "SETGID", "SETUID", "SETFCAP",
                       "SETPCAP", "NET_BIND_SERVICE", "SYS_CHROOT", "KILL", "AUDIT_WRITE")
# Every Linux capability (capabilities(7)): what a request may name in CapDrop.
LINUX_CAPS = frozenset((
    "CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH", "FOWNER", "FSETID", "KILL", "SETGID", "SETUID", "SETPCAP",
    "LINUX_IMMUTABLE", "NET_BIND_SERVICE", "NET_BROADCAST", "NET_ADMIN", "NET_RAW", "IPC_LOCK", "IPC_OWNER",
    "SYS_MODULE", "SYS_RAWIO", "SYS_CHROOT", "SYS_PTRACE", "SYS_PACCT", "SYS_ADMIN", "SYS_BOOT", "SYS_NICE",
    "SYS_RESOURCE", "SYS_TIME", "SYS_TTY_CONFIG", "MKNOD", "LEASE", "AUDIT_WRITE", "AUDIT_CONTROL", "SETFCAP",
    "MAC_OVERRIDE", "MAC_ADMIN", "SYSLOG", "WAKE_ALARM", "BLOCK_SUSPEND", "AUDIT_READ", "PERFMON", "BPF",
    "CHECKPOINT_RESTORE"))
# `VolumeOptions.Subpath` of a mount needs this API version of the daemon (Docker Engine 26.0).
SUBPATH_API = (1, 45)
# The `platform` query of `GET /images/get` (`docker image save --platform`) needs this API version (Docker Engine 28.0).
SAVE_PLATFORM_API = (1, 48)
# The only platform of the VM's images (pulls and builds are linux/amd64), as the CLI encodes it: an OCI platform in JSON.
SAVE_PLATFORM = {"os": "linux", "architecture": "amd64"}
SAVE_CHECK_SECONDS = 5  # how often a save that is being sent checks that its grant is still active
OCI_PLATFORM_KEYS = {"os", "architecture", "variant", "os.version", "os.features"}
COUNTED_STATES = ("created", "running", "paused", "restarting")
BINDABLE_SUBDIRS = ("repo", "results")
DOCKER_SOCKET_PATHS = ("/var/run/docker.sock", "/run/docker.sock", CONTAINER_SOCKET)
NETWORK_POOLS = (ipaddress.ip_network("10.211.0.0/16"), ipaddress.ip_network("10.212.0.0/16"))
LIFECYCLE_TIMEOUT = 330
INFO_FIELDS = ("ServerVersion", "OSType", "Architecture", "OperatingSystem", "OSVersion", "KernelVersion", "Driver",
               "CgroupDriver", "CgroupVersion", "DefaultRuntime", "SecurityOptions", "IndexServerAddress",
               "ExperimentalBuild", "Isolation", "LoggingDriver")

CREATE_CONFIG_KEYS = {
    "Name", "Hostname", "Domainname", "User", "AttachStdin", "AttachStdout", "AttachStderr", "ExposedPorts", "Tty",
    "OpenStdin", "StdinOnce", "Env", "Cmd", "Healthcheck", "ArgsEscaped", "Image", "Volumes", "WorkingDir",
    "Entrypoint", "NetworkDisabled", "MacAddress", "OnBuild", "Labels", "StopSignal", "StopTimeout", "Shell",
    "HostConfig", "NetworkingConfig",
}
HOSTCONFIG_KEYS = {
    "Binds", "Mounts", "NetworkMode", "PortBindings", "PublishAllPorts", "AutoRemove", "ReadonlyRootfs", "Tmpfs",
    "ShmSize", "Init", "NanoCpus", "CpuQuota", "CpuPeriod", "Memory", "MemorySwap", "PidsLimit", "GroupAdd",
    "CapAdd", "CapDrop", "SecurityOpt", "RestartPolicy", "LogConfig", "MaskedPaths", "ReadonlyPaths", "Dns",
    "DnsOptions", "DnsSearch", "ExtraHosts", "OomScoreAdj", "MemorySwappiness", "CpuShares", "CgroupnsMode",
    "Ulimits", "ConsoleSize",
}
HOSTCONFIG_MUST_BE_EMPTY = ("Dns", "DnsOptions", "DnsSearch", "Ulimits", "MaskedPaths", "ReadonlyPaths")
ENDPOINT_KEYS = {"Aliases", "IPAMConfig", "Links", "DriverOpts", "MacAddress", "EndpointID", "Gateway", "IPAddress",
                 "IPPrefixLen", "IPv6Gateway", "GlobalIPv6Address", "GlobalIPv6PrefixLen", "NetworkID", "DNSNames",
                 "GwPriority", "LinkLocalIPs", "InterfaceName"}
SECURITY_OPT_CHOICES = {"label=disable": "label", "no-new-privileges=false": "new_privileges",
                        "no-new-privileges:false": "new_privileges"}
ENDPOINT_MUST_BE_EMPTY = ("IPAMConfig", "Links", "DriverOpts", "MacAddress", "LinkLocalIPs")

_VALID_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,150}")
# A tag in some grant's own namespace (`pg-<first 12 of its id>/`): never a name the VM's cache shares.
_GRANT_TAG = re.compile(r"pg-[0-9a-f]{12}/")
_EXEC_USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,63})?")
_VERSION_PREFIX = re.compile(r"^(/v[0-9]+(?:\.[0-9]+)*)(/.*)$")


def _empty(value):
    return value in (None, False, 0, "", [], {})


def _refuse(code, message, exit_code=EXIT_USAGE, **kwargs):
    return BrokerError(code, message, exit_code, **kwargs)


# ---------------------------------------------------------------- decisions


@dataclass
class Request:
    method: str
    target: str
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    # The body not read yet (`POST /images/load`, spooled by the policy): a reader with read(n); else None.
    stream: object = None

    def __post_init__(self):
        parsed = urllib.parse.urlsplit(self.target)
        match = _VERSION_PREFIX.match(parsed.path)
        self.version, self.route = (match.group(1), match.group(2)) if match else ("", parsed.path)
        self.query_string = parsed.query
        self.query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    def json(self):
        if not self.body or self.body.strip() in (b"", b"null"):
            return {}
        try:
            value = json.loads(self.body)
        except ValueError:
            raise _refuse("invalid_request", "Request body is not JSON") from None
        if not isinstance(value, dict):
            raise _refuse("invalid_request", "Request body must be a JSON object")
        return value

    def one(self, name, default=""):
        values = self.query.get(name, [default])
        if len(values) != 1:
            raise _refuse("invalid_request", f"Pass {name} once")
        return values[0]


@dataclass
class Reply:
    status: int
    body: object = None
    raw: bytes = None
    content_type: str = "application/json"


@dataclass
class Forward:
    """Relay the request to the daemon and the response back, byte for byte (streams, hijack)."""

    method: str
    path: str
    body: bytes = b""
    content_type: str = None
    long_lived: bool = False


@dataclass
class Stream:
    """A 200 response written by `produce(write)`: JSON lines (pull and build progress), or a body of `content_type`
    sent `chunked`, so that one cut short is an error to the client and not its end (an image archive).
    `prepare`, when set, opens the producer after admission to the stream pool and before sending the headers."""

    produce: object = None
    content_type: str = "application/json"
    chunked: bool = False
    prepare: object = None

    def producer(self):
        return contextlib.nullcontext(self.produce) if self.prepare is None else self.prepare()


# ---------------------------------------------------------------- host checks


def host_port_listening(port, proto):
    """True when something on the host already listens on this port (any address)."""
    suffix = ":" + format(port, "04X")
    tables = ("/proc/net/tcp", "/proc/net/tcp6") if proto == "tcp" else ("/proc/net/udp", "/proc/net/udp6")
    for table in tables:
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) >= 4 and fields[1].upper().endswith(suffix) and (proto == "udp" or fields[3] == "0A"):
                return True
    return False


def host_ipv4_routes():
    """IPv4 host routes except Docker bridges; used to keep a requested subnet off the LAN."""
    try:
        process = subprocess.run(["ip", "-j", "-4", "route", "show", "table", "all"], capture_output=True, text=True,
                                 timeout=5)
        if process.returncode:
            raise ValueError("ip route failed")
        routes = []
        for item in json.loads(process.stdout):
            device, destination = item.get("dev", ""), item.get("dst", "default")
            if destination == "default" or device == "docker0" or re.fullmatch(r"br-[0-9a-f]+", device):
                continue
            network = ipaddress.ip_network(destination, strict=False)
            if network.version == 4 and network.prefixlen:
                routes.append(network)
        return routes
    except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
        raise _refuse("network_routes_unavailable", "Host routes cannot be read; explicit subnet refused",
                      EXIT_INFRASTRUCTURE) from None


# ---------------------------------------------------------------- broker


class Broker:
    def __init__(self, root, gid, docker, *, features=None, native=None, on_change=None, before_effect=None,
                 port_listening=host_port_listening, host_routes=host_ipv4_routes):
        self.root = Path(root)
        self.fence = fence.Fence(root, gid)
        self.gid = gid
        self.docker = docker
        self.features = dict(features or {})
        self.native = native or preparation.Native(docker)
        self.on_change = on_change or (lambda: None)
        # Called before a request that creates effects (fence.CLOSES): the OOM watch takes its start position.
        self.before_effect = before_effect or (lambda: None)
        self.port_listening = port_listening
        self.host_routes = host_routes
        # Requests are served in threads: a budget check and the create or start it admits happen under this lock,
        # so two of them never both count the same room.
        self.budget_lock = threading.RLock()
        # Image removals of the grant one at a time: the bindings of names to images are rewritten only by them.
        self.alias_lock = threading.Lock()

    def grant(self):
        return Grant.from_record(load_grant_record(self.root, self.gid))

    def handle(self, request):
        grant = self.grant()
        if not grant.active:
            state = "being released" if grant.closing else grant.state
            raise _refuse("grant_closed", f"Grant is {state}; the broker serves only open grants", EXIT_STATE)
        if request_class(request.method, request.route) == fence.CLOSES:
            self.before_effect()
        return _Session(self, grant, request).route()


_ROUTES = (
    (("GET", "HEAD"), r"/_ping", "forward_plain"),
    (("GET",), r"/version", "forward_plain"),
    (("GET",), r"/info", "info"),
    (("GET",), r"/events", "events"),
    (("GET",), r"/containers/json", "containers_list"),
    (("POST",), r"/containers/create", "container_create"),
    (("GET", "HEAD", "POST", "PUT", "DELETE"), r"/containers/(?P<ref>[^/]+)(?P<tail>/[a-z]+)?", "container"),
    (("POST",), r"/exec/(?P<ref>[^/]+)/(?P<action>start|resize)", "exec_action"),
    (("GET",), r"/exec/(?P<ref>[^/]+)/(?P<action>json)", "exec_action"),
    (("GET",), r"/images/json", "images_list"),
    (("POST",), r"/images/create", "image_pull"),
    (("POST",), r"/build", "image_build"),
    (("POST",), r"/commit", "image_commit"),
    (("POST",), r"/images/load", "image_load"),
    (("GET",), r"/images/get", "images_save"),
    (("GET",), r"/images/(?P<ref>.+)/get", "image_save_one"),
    (("GET",), r"/images/(?P<ref>.+)/json", "image_inspect"),
    (("DELETE",), r"/images/(?P<ref>.+)", "image_delete"),
    (("GET",), r"/networks", "networks_list"),
    (("POST",), r"/networks/create", "network_create"),
    (("GET", "DELETE"), r"/networks/(?P<ref>[^/]+)", "network"),
    (("POST",), r"/networks/(?P<ref>[^/]+)/(?P<action>connect|disconnect)", "network_attach"),
    (("POST",), r"/progon/quiesce/(?P<action>close|wait|verified)", "quiesce"),
    (("GET",), r"/progon/quiesce/(?P<action>status)", "quiesce"),
    (("GET",), r"/volumes", "volumes_list"),
    (("POST",), r"/volumes/create", "volume_create"),
    (("GET", "DELETE"), r"/volumes/(?P<ref>[^/]+)", "volume"),
)
_CONTAINER_ENDPOINTS = {
    ("GET", "/json"), ("GET", "/logs"), ("GET", "/stats"), ("GET", "/top"), ("GET", "/changes"),
    ("GET", "/archive"), ("HEAD", "/archive"), ("PUT", "/archive"),
    ("POST", "/wait"), ("POST", "/attach"), ("POST", "/resize"), ("POST", "/exec"), ("POST", "/start"),
    ("POST", "/restart"), ("POST", "/stop"), ("POST", "/kill"), ("POST", "/pause"), ("POST", "/unpause"),
    ("POST", "/rename"), ("DELETE", ""),
}
_COMPILED_ROUTES = tuple((methods, re.compile(pattern), handler) for methods, pattern, handler in _ROUTES)
# Image endpoints the allow-list leaves out, which still answer a reserved name as every image channel does
_IMAGE_ACTION = re.compile(r"/images/(?P<ref>.+)/(?P<action>history|tag|push)")
_CLOSES_HANDLERS = {"container_create", "image_pull", "image_build", "image_commit", "image_load", "network_create",
                    "volume_create"}
_CLOSES_CONTAINER_TAILS = {"/start", "/restart", "/exec"}


def request_class(method, route):
    """How the end-of-run fence sees a request: control (quiesce calls), read, counted, or counted and refused
    once the fence is closed (the requests that create effects)."""
    for methods, pattern, handler in _COMPILED_ROUTES:
        match = pattern.fullmatch(route)
        if not match or method not in methods:
            continue
        if handler == "quiesce":
            return fence.CONTROL
        if method in ("GET", "HEAD"):
            return fence.READ
        if handler in _CLOSES_HANDLERS:
            return fence.CLOSES
        if handler == "container":
            tail = match.group("tail") or ""
            if tail in _CLOSES_CONTAINER_TAILS:
                return fence.CLOSES
            if tail in ("/wait", "/attach", "/resize"):
                return fence.READ  # no effect of their own
        if handler == "exec_action" and match.group("action") == "resize":
            return fence.READ
        if handler == "exec_action" and match.group("action") == "start":
            return fence.CLOSES
        if handler == "network_attach" and match.group("action") == "connect":
            return fence.CLOSES
        return fence.COUNTED
    return fence.READ  # an endpoint that is denied anyway


class _Session:
    """One request against one grant snapshot."""

    def __init__(self, broker, grant, request):
        self.broker = broker
        self.docker = broker.docker
        self.root = broker.root
        self.grant = grant
        self.request = request
        self.prefix = grant.prefix
        self._labelled = None
        self._container_images = None
        self._default_network = None
        self._bind_volumes = {}
        self._bind_roots_pinned = False

    # -------------------------------------------------------- routing

    def route(self):
        request = self.request
        for methods, pattern, handler in _COMPILED_ROUTES:
            match = pattern.fullmatch(request.route)
            if match and request.method in methods:
                arguments = {k: urllib.parse.unquote(v) if isinstance(v, str) else v
                             for k, v in match.groupdict().items()}
                return getattr(self, handler)(**arguments)
        match = _IMAGE_ACTION.fullmatch(request.route)
        if match:
            # Outside the allow-list, but never a way to the key images: under a reserved name the image is absent to
            # a read and refused to a change, as on every other channel.
            ref, action = urllib.parse.unquote(match.group("ref")), match.group("action")
            if action == "history" and request.method == "GET" and imagestore.is_reserved(ref):
                raise BrokerError("not_found", f"No such image: {ref}", EXIT_STATE, http_status=404)
            if action in ("tag", "push") and request.method == "POST":
                _refuse_reserved([ref] + (request.query.get("repo", []) if action == "tag" else []))
        raise _refuse("unsupported_endpoint", f"Docker endpoint denied: {request.method} {request.route}",
                      EXIT_STATE, http_status=403)

    def upstream(self, path, query=None):
        """Daemon path with the caller's API version; `query` defaults to the caller's query string."""
        if query is None:
            query_string = self.request.query_string
        else:
            query_string = urllib.parse.urlencode(query, doseq=True)
        return self.request.version + path + ("?" + query_string if query_string else "")

    def call(self, method, path, body=None, query=None, timeout=None):
        status, value = self.docker.call(method, self.upstream(path, query), body, timeout=timeout)
        return Reply(status, value if status != 204 else None)

    # -------------------------------------------------------- names and ownership

    def actual(self, name):
        if not isinstance(name, str) or not _VALID_NAME.fullmatch(name):
            raise _refuse("invalid_name", "Names must match [A-Za-z0-9][A-Za-z0-9_.-]*")
        return name if name.startswith(self.prefix) else self.prefix + name

    def shown(self, name):
        if not isinstance(name, str):
            return name
        if name.startswith("/" + self.prefix):
            return "/" + name[len(self.prefix) + 1:]
        if name.startswith(self.prefix):
            return name[len(self.prefix):]
        return name

    def lookup(self, kind, ref):
        """The owned container/network/volume named or identified by `ref`; foreign or absent is not_found."""
        if not isinstance(ref, str) or not ref or len(ref) > 256 or "\x00" in ref:
            raise not_found(kind[:-1])
        candidates = [ref] if ref.startswith(self.prefix) else [self.prefix + ref, ref]
        for candidate in candidates:
            path = f"/{kind}/{quote(candidate)}" + ("/json" if kind == "containers" else "")
            value = self.docker.get_or_none(path)
            if not isinstance(value, dict):
                continue
            labels = (value.get("Config") or {}).get("Labels") if kind == "containers" else value.get("Labels")
            if self.grant.owns(labels):
                return value
        raise not_found(kind[:-1])

    def owned_container(self, ref):
        return self.lookup("containers", ref)

    def logical_alias(self, daemon_name):
        """The container name the caller knows (the daemon's without the grant's prefix), else None.

        Docker makes a container's name a DNS name in every user-defined network it is on; the daemon knows
        the container as `pg-<12>-<name>`, so the broker adds `<name>` as an alias of its endpoints there."""
        if not isinstance(daemon_name, str):
            return None
        name = self.shown(daemon_name.lstrip("/"))
        return name if _VALID_NAME.fullmatch(name) else None

    def container_images(self):
        """{container id: the image reference its create gave}, from the grant record (read once a request)."""
        if self._container_images is None:
            kept = load_grant_record(self.root, self.grant.gid).get("container_images")
            self._container_images = kept if isinstance(kept, dict) else {}
        return self._container_images

    def keep_state(self, container):
        """Record a container's last state for the grant diagnostics before it is removed (best effort)."""
        try:
            store.append_container_state(self.root, self.grant.gid, container)
        except Exception:
            logging.getLogger("progon.broker").exception("container state not recorded")

    def owned_network(self, ref):
        if ref == "bridge":
            return self.default_network()
        return self.lookup("networks", ref)

    def held_containers(self):
        """Every container labelled for the grant, the server-managed ones included (the budget counts them)."""
        if self._labelled is None:
            filters = json.dumps({"label": [f"{GRANT_LABEL}={self.grant.gid}", f"{OWNER_LABEL}={self.grant.owner}"]})
            items = self.docker.json("GET", with_query("/containers/json", {"all": "1", "filters": filters}))
            self._labelled = [item for item in items if self.grant.holds(item.get("Labels"))]
        return self._labelled

    def labelled_containers(self):
        """The grant's containers the run may see and manage."""
        return [item for item in self.held_containers() if self.grant.owns(item.get("Labels"))]

    def default_network(self, create=True):
        """The grant network made by the core, else the broker's own default bridge (created on demand)."""
        if self._default_network is not None:
            return self._default_network
        for name in (grant_network_name(self.grant.gid), self.prefix + "default"):
            value = self.docker.get_or_none(f"/networks/{quote(name)}")
            if isinstance(value, dict) and self.grant.owns(value.get("Labels")):
                self._default_network = value
                return value
        if not create:
            return None
        name = self.prefix + "default"
        status, value = self.docker.call("POST", "/networks/create",
                                         {"Name": name, "Driver": "bridge", "Labels": self.grant.labels})
        if status >= 400 and status != 409:
            raise DockerError(status, "default network not created")
        self._default_network = self.lookup("networks", name)
        return self._default_network

    def scoped_query(self, listed=None):
        """The caller's query with the grant's label filters added to `filters`. With `listed`, the kind of a list
        (containers, networks, volumes), its `name` filter matches the names the caller knows."""
        query = {k: list(v) for k, v in self.request.query.items()}
        filters = _parse_filters(query)
        if listed and "name" in filters:
            filters["name"] = [daemon for pattern in filters["name"]
                               for daemon in _daemon_name_patterns(pattern, self.prefix, listed == "containers")]
        labels = filters.setdefault("label", [])
        for label in (f"{GRANT_LABEL}={self.grant.gid}", f"{OWNER_LABEL}={self.grant.owner}"):
            if label not in labels:
                labels.append(label)
        query["filters"] = [json.dumps(filters)]
        return query

    # -------------------------------------------------------- budget

    def used_caps(self, exclude=None):
        cpu, memory = preparation.held_reservation(self.root, self.grant.gid)
        for item in self.held_containers():
            if item.get("Id") == exclude or item.get("State") not in COUNTED_STATES:
                continue
            container = self.docker.get_or_none(f"/containers/{item['Id']}/json")
            if not isinstance(container, dict):
                continue
            host = container.get("HostConfig") or {}
            nano = host.get("NanoCpus") or 0
            if not nano and (host.get("CpuQuota") or 0) > 0:
                nano = host["CpuQuota"] / (host.get("CpuPeriod") or 100000) * 1e9
            cpu += nano / 1e9
            memory += int(host.get("Memory") or 0)
        return cpu, memory

    def check_budget(self, cpu_nano, memory, exclude=None):
        used_cpu, used_memory = self.used_caps(exclude)
        if used_cpu + cpu_nano / 1e9 > self.grant.cpu + 1e-9 or used_memory + memory > self.grant.memory_bytes:
            raise _refuse("budget_exceeded", "The grant's containers would exceed its CPU or memory", EXIT_CAPACITY,
                          http_status=403,
                          details={"used_cpu": round(used_cpu, 3), "used_memory_bytes": int(used_memory),
                                   "requested_cpu": round(cpu_nano / 1e9, 3), "requested_memory_bytes": int(memory),
                                   "limit_cpu": self.grant.cpu, "limit_memory_bytes": self.grant.memory_bytes})

    def container_caps(self, host):
        cpu = host.get("NanoCpus") or 0
        if not cpu and (host.get("CpuQuota") or 0) > 0:
            period = host.get("CpuPeriod") or 100000
            if isinstance(period, bool) or not isinstance(period, (int, float)) or period <= 0:
                raise _refuse("invalid_budget", "Invalid CPU period")
            cpu = host["CpuQuota"] / period * 1e9
        if not cpu:
            cpu = min(DEFAULT_CPU, self.grant.cpu) * 1e9
        memory = host.get("Memory") or min(DEFAULT_MEMORY, self.grant.memory_bytes)
        for value in (cpu, memory):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise _refuse("invalid_budget", "CPU and memory must be numbers")
        if not 0 < cpu <= self.grant.cpu * 1e9 or not MIN_MEMORY <= memory <= self.grant.memory_bytes:
            raise _refuse("budget_exceeded", "One container may not exceed the grant's CPU or memory", EXIT_CAPACITY,
                          http_status=403, details={"limit_cpu": self.grant.cpu,
                                                    "limit_memory_bytes": self.grant.memory_bytes})
        return int(cpu), int(memory)

    # -------------------------------------------------------- images

    def visible_image_ids(self):
        ids = preparation.grant_image_ids(self.root, self.grant.gid)
        ids.update(item.get("ImageID") for item in self.labelled_containers() if item.get("ImageID"))
        runner = self.broker.features.get("runner_image") or self.grant.spec.get("image")
        if isinstance(runner, str) and runner:
            image = self.docker.get_or_none(f"/images/{quote(runner)}/json")
            if isinstance(image, dict) and image.get("Id"):
                ids.add(image["Id"])
        return ids

    def resolve_image(self, ref, as_pulled=False):
        """(actual reference, image object) for a visible image, else not_found like the daemon. `as_pulled`: a tag
        the grant pulled is the image its pull answered (a container's image), not where the tag points now."""
        if not isinstance(ref, str) or not ref or ref.startswith("-") or len(ref) > 512:
            raise _refuse("invalid_image", "Image reference required")
        if imagestore.is_reserved(ref):
            # The repository of key images, in any spelling: absent to the run, though the image is the run image
            # of its grant (that one is reached by its id) or has the id of an image the run sees by another name.
            raise BrokerError("not_found", f"No such image: {ref}", EXIT_STATE, http_status=404)
        if _other_grants_ref(ref, self.grant.gid):
            # Another grant's namespace is that grant's alone, though its image is one this grant sees (same content).
            raise BrokerError("not_found", f"No such image: {ref}", EXIT_STATE, http_status=404)
        aliases = preparation.image_aliases(self.root, self.grant.gid)
        actual = aliases.get(ref, ref)
        if as_pulled and ref not in aliases and not imageid.is_digest_ref(ref) and "@" not in ref:
            # a tag the grant pulled is the image its pull answered, while the daemon still has it
            pulled = preparation.pulled_images(self.root, self.grant.gid).get(preparation.canonical_reference(ref))
            if pulled and self.docker.get_or_none(f"/images/{quote(pulled)}/json") is not None:
                actual = pulled
        image = self.docker.get_or_none(f"/images/{quote(actual)}/json")
        if image is None and imageid.is_digest_ref(actual):
            # A config digest of a daemon that names images by manifest digest (containerd image store).
            resolved = imageid.resolve(self.root, self.docker, actual)
            if resolved and resolved != actual:
                actual = resolved
                image = self.docker.get_or_none(f"/images/{quote(actual)}/json")
        if not isinstance(image, dict) or image.get("Id") not in self.visible_image_ids():
            raise BrokerError("not_found", f"No such image: {ref}", EXIT_STATE, http_status=404)
        return actual, image

    def present_image(self, image):
        image = dict(image)
        aliases = preparation.image_aliases(self.root, self.grant.gid)
        own = image_namespace(self.grant.gid) + "/"
        tags = [tag for tag in image.get("RepoTags") or [] if isinstance(tag, str)]
        shown = []
        for tag in tags:
            if tag.removeprefix("docker.io/").startswith(own):
                shown.extend(requested for requested, actual in aliases.items() if actual == tag)
            elif not _other_grants_ref(tag, self.grant.gid) and not imagestore.is_reserved(tag):
                # another grant's tag of the same image is its alone; a key image's name is the server's
                shown.append(tag)
        image["RepoTags"] = shown
        # The digest references alike: one of the grant's own repository is the run's under the names it gave the
        # tags of that repository on this image (`own@<digest>` for `own:1`), another grant's is left out.
        digests = []
        for reference in image.get("RepoDigests") or []:
            if not isinstance(reference, str) or "@" not in reference:
                continue
            repo, _, digest = reference.partition("@")
            if repo.removeprefix("docker.io/").startswith(own):
                for requested, actual in aliases.items():
                    if actual in tags and _repository(actual) == repo.removeprefix("docker.io/"):
                        digests.append(f"{_repository(requested)}@{digest}")
            elif not _other_grants_ref(reference, self.grant.gid) and not imagestore.is_reserved(reference):
                digests.append(reference)
        if "RepoDigests" in image:
            image["RepoDigests"] = list(dict.fromkeys(digests))
        return image

    # -------------------------------------------------------- presentation

    def present_networks(self, networks, daemon_name=None):
        """The networks of a container as the daemon has them, under the names the caller knows (the grant's
        prefix is dropped). One endpoint is one entry: a `range` over the networks yields each address once.
        `/networks/bridge` and `--network bridge` still reach the grant's default network; it is not listed
        a second time as `bridge` in a container's networks. An endpoint's `DNSNames` leave out
        the container's daemon name (`daemon_name`, the prefixed one): the names the caller gave (its
        container name is an alias on its own networks, see `logical_alias`) stay."""
        if not isinstance(networks, dict):
            return networks
        shown = {}
        for name, endpoint in networks.items():
            if isinstance(endpoint, dict) and daemon_name and isinstance(endpoint.get("DNSNames"), list):
                endpoint = dict(endpoint, DNSNames=[dns for dns in endpoint["DNSNames"] if dns != daemon_name])
            shown[self.shown(name)] = endpoint
        return shown

    def present_container(self, container, requested_mounts=None):
        """The container under the names the caller knows. `requested_mounts` is HostConfig.Mounts when the
        container itself (a list entry) lacks it."""
        container = copy.deepcopy(container)
        daemon_name = container.get("Name")
        if not isinstance(daemon_name, str) and isinstance(container.get("Names"), list) and container["Names"]:
            daemon_name = container["Names"][0]
        daemon_name = daemon_name.lstrip("/") if isinstance(daemon_name, str) else None
        if "Name" in container:
            container["Name"] = self.shown(container["Name"])
        if isinstance(container.get("Names"), list):
            container["Names"] = [self.shown(name) for name in container["Names"]]
        # The image as the create named it, as Docker shows it (`Image` of a list entry, `Config.Image` of inspect); the
        # daemon has the id the broker created it from. The reference is the grant record's, by the container's id: a
        # container without one there keeps what the daemon says. The id stays in `ImageID` (list), `Image` (inspect).
        reference = self.container_images().get(container.get("Id"))
        if isinstance(reference, str):
            config = container.get("Config")
            if isinstance(config, dict):  # inspect
                config["Image"] = reference
            elif "Image" in container:  # a list entry
                container["Image"] = reference
        host = container.get("HostConfig")
        if isinstance(host, dict) and isinstance(host.get("NetworkMode"), str):
            host["NetworkMode"] = self.shown(host["NetworkMode"])
        settings = container.get("NetworkSettings")
        if isinstance(settings, dict) and "Networks" in settings:
            settings["Networks"] = self.present_networks(settings["Networks"], daemon_name)
        if requested_mounts is None and isinstance(host, dict):
            requested_mounts = host.get("Mounts")
        sources = self.bind_sources(requested_mounts)
        bases = self.bind_volume_bases()
        for mount in container.get("Mounts") or []:
            if isinstance(mount, dict) and mount.get("Type") == "volume" and mount.get("Name") in bases:
                # A `MountPoint` always has a bool RW; it is the daemon's own, never left null.
                destination, writable = mount.get("Destination"), mount.get("RW") is not False
                source = sources.get(_clean_target(destination), bases[mount["Name"]])
                mount.clear()
                mount.update(Type="bind", Source=source, Destination=destination, Mode="", RW=writable,
                             Propagation="rprivate")
            if isinstance(mount, dict) and mount.get("Name"):
                mount["Name"] = self.shown(mount["Name"])
            if isinstance(mount, dict) and mount.get("Type") == "bind":
                mount["Source"] = self.runner_path(mount.get("Source"))
        if isinstance(host, dict):
            for mount in host.get("Mounts") or []:
                if isinstance(mount, dict) and mount.get("Type") == "bind":
                    mount["Source"] = self.runner_path(mount.get("Source"))
                elif isinstance(mount, dict) and mount.get("Type") == "volume" and mount.get("Source") in bases:
                    target, read_only = mount.get("Target"), mount.get("ReadOnly") is True
                    source = sources.get(_clean_target(target), bases[mount["Source"]])
                    mount.clear()
                    # As the daemon encodes a `mount.Mount`: ReadOnly is `omitempty`, left out when false (a null
                    # breaks strict clients).
                    mount.update(Type="bind", Source=source, Target=target, **({"ReadOnly": True} if read_only else {}),
                                 BindOptions={"Propagation": "rprivate"})
            if isinstance(host.get("Binds"), list):
                host["Binds"] = [self.runner_bind(bind) for bind in host["Binds"]]
        return container

    def bind_volume_bases(self):
        """{daemon name of a bind volume: the directory it stands for in the run container's terms}."""
        return {self.prefix + name: (CONTAINER_WORKDIR + "/" + directory if directory else CONTAINER_WORKDIR)
                for directory, name in BIND_VOLUMES.items()}

    def bind_sources(self, mounts):
        """{cleaned target: bind source as create accepted it} of the binds among HostConfig.Mounts as the broker
        sent them (a bind volume and its subpath)."""
        bases = self.bind_volume_bases()
        sources = {}
        for mount in mounts or []:
            if isinstance(mount, dict) and mount.get("Type") == "volume" and mount.get("Source") in bases:
                subpath = (mount.get("VolumeOptions") or {}).get("Subpath") or ""
                base = bases[mount["Source"]]
                sources[_clean_target(mount.get("Target"))] = base + "/" + subpath if subpath else base
        return sources

    def check_bind_roots_pinned(self):
        """Refuse a bind below the workdir unless the run container has repo/ and results/ as mounts of their own.
        A mount point cannot be renamed or replaced from inside the container, so the directory a bind volume
        stands for stays the one the core made; without them the run could rename repo/ and have the daemon mount
        whatever took its place (the volume's device is resolved at every start). Never widened to the workdir:
        that would put home/ (the netrc) and the server's files inside the volume."""
        if self._bind_roots_pinned:
            return
        cid = self.grant.run_container
        runner = self.docker.get_or_none(f"/containers/{quote(cid)}/json") if cid else None
        mounts = runner.get("Mounts") if isinstance(runner, dict) else None
        sources = {mount.get("Destination"): mount.get("Source") for mount in mounts or []
                   if isinstance(mount, dict) and mount.get("Type") == "bind"}
        host = workdir(self.root, self.grant.gid)
        for directory in BIND_VOLUMES:
            if sources.get(CONTAINER_WORKDIR + "/" + directory) not in (str(host / directory),
                                                                       str(host.resolve() / directory)):
                raise _refuse("binds_unavailable", "Binds below /work need the run container's own mounts of "
                              "/work/repo and /work/results, which this run container lacks", EXIT_INFRASTRUCTURE,
                              http_status=503, details={"missing": CONTAINER_WORKDIR + "/" + directory})
        self._bind_roots_pinned = True

    def bind_volume(self, directory):
        """The daemon name of the grant's bind-type local volume of `directory` (repo or results), made on first
        use. A bind is a subpath of it: at every start the daemon resolves the subpath,
        symlinks followed, and refuses a result outside the volume's directory, so a component the run swaps
        after create cannot lead out of it. The volume is the server's: the run cannot see, mount, create or
        remove it by name."""
        if directory not in self._bind_volumes:
            name = self.prefix + BIND_VOLUMES[directory]
            options = {"type": "none", "o": "bind", "device": str(workdir(self.root, self.grant.gid) / directory)}
            volume = self.docker.get_or_none(f"/volumes/{quote(name)}")
            if volume is None:
                volume = self.docker.json("POST", "/volumes/create", {
                    "Name": name, "Driver": "local", "DriverOpts": options,
                    "Labels": dict(self.grant.labels, **{ROLE_LABEL: WORKDIR_ROLE})})
            labels = volume.get("Labels") if isinstance(volume, dict) else None
            if (not isinstance(volume, dict) or not self.grant.holds(labels) or labels.get(ROLE_LABEL) != WORKDIR_ROLE
                    or volume.get("Driver") != "local" or (volume.get("Options") or {}) != options):
                raise _refuse("ownership_mismatch", "The grant's bind volume is not the one the broker made",
                              EXIT_OWNERSHIP, http_status=409, details={"volume": name})
            self._bind_volumes[directory] = name
        return self._bind_volumes[directory]

    def check_subpath_support(self):
        """Refuse a workdir bind on a daemon older than API v1.45 (Docker Engine 26.0), which has no volume subpaths,
        with the broker's own refusal instead of the daemon's version error."""
        self.require_api(SUBPATH_API, "26.0", "binds")

    def require_api(self, wanted, engine, feature):
        """Refuse with `docker_engine_too_old` (503) when the daemon's API version (`GET /version`) is older than
        `wanted`, the version of Docker Engine `engine` that brought `feature`."""
        value = self.docker.json("GET", "/version")
        reported = value.get("ApiVersion") if isinstance(value, dict) else None
        required = "%d.%d" % wanted
        if not isinstance(reported, str) or _api_older("/v" + reported, wanted) or not re.fullmatch(
                r"[0-9]+\.[0-9]+", reported):
            raise _refuse("docker_engine_too_old", f"Docker Engine {engine}+ required for {feature} (API v{required}; "
                          f"the daemon has {reported if isinstance(reported, str) else 'no version'})",
                          EXIT_INFRASTRUCTURE, http_status=503,
                          details={"api_version": str(reported)[:16], "required": required})

    def runner_paths(self):
        """(host path, path in the run container) for every host path a grant container can bind (none
        lies inside another): the broker socket (shown where the run container has it; one container path for every requested
        socket path), the broker's tools directory and the grant workdir."""
        workdir_path = workdir(self.root, self.grant.gid)
        pairs = [(str(socket_path(self.root, self.grant.gid)), CONTAINER_SOCKET),
                 (str(tools_dir(self.root, self.grant.gid)), CONTAINER_TOOLS),
                 (str(workdir_path), CONTAINER_WORKDIR)]
        resolved = workdir_path.resolve()
        if resolved != workdir_path:
            pairs.append((str(resolved), CONTAINER_WORKDIR))
        return pairs

    def runner_path(self, source):
        """A bind source the daemon reports (a host path) as the run container sees it, so inspect shows what
        create accepted and no host path of the grant."""
        if not isinstance(source, str):
            return source
        for host_path, shown in self.runner_paths():
            if source == host_path:
                return shown
            if source.startswith(host_path + "/") and shown != CONTAINER_SOCKET:
                return shown + source[len(host_path):]
        return source

    def runner_bind(self, bind):
        if not isinstance(bind, str) or not bind.startswith("/"):
            return bind
        source, separator, rest = bind.partition(":")
        return self.runner_path(source) + separator + rest

    def present_network(self, network, as_bridge=False):
        network = copy.deepcopy(network)
        network["Name"] = "bridge" if as_bridge else self.shown(network.get("Name"))
        for endpoint in (network.get("Containers") or {}).values():
            if isinstance(endpoint, dict) and endpoint.get("Name"):
                endpoint["Name"] = self.shown(endpoint["Name"])
        return network

    def present_volume(self, volume):
        volume = dict(volume)
        volume["Name"] = self.shown(volume.get("Name"))
        return volume

    # -------------------------------------------------------- system

    def forward_plain(self):
        return Forward(self.request.method, self.upstream(self.request.route))

    def quiesce(self, action):
        gate = self.broker.fence
        if action == "status":
            return Reply(200, dict(gate.snapshot(), jobs=self.job_states(), containers=self.inventory_summary()))
        if action == "close":
            return Reply(200, gate.close(self.grant.run_container))
        if action == "wait":
            try:
                seconds = int(self.request.one("timeout", str(fence.DEFAULT_WAIT_SECONDS)))
            except ValueError:
                raise _refuse("invalid_timeout", "timeout is a number of seconds") from None
            return Reply(200, gate.wait(seconds, self.job_states))
        return Reply(200, gate.verify(self.job_states, self.inventory))

    def job_states(self):
        return [job.get("state") for job in preparation.grant_jobs(self.root, self.grant.gid)]

    def inventory(self):
        """(the protected runner is the recorded container with both labels, the other containers of the grant)."""
        runner_id = self.grant.run_container
        runner_ok, others = False, []
        for item in self.labelled_containers():
            labels = item.get("Labels") or {}
            if runner_id and item.get("Id") == runner_id and labels.get("progon.role") == "run":
                runner_ok = True
            else:
                others.append({"id": str(item.get("Id"))[:12], "state": item.get("State"),
                               "names": [str(n) for n in item.get("Names") or []][:2]})
        return runner_ok, others

    def inventory_summary(self):
        runner_ok, others = self.inventory()
        return {"runner_ok": runner_ok, "others": len(others),
                "others_running": sum(1 for item in others if item["state"] == "running")}

    def info(self):
        raw = self.docker.json("GET", "/info")
        info = {key: raw[key] for key in INFO_FIELDS if key in raw}
        # The image store kind only: buildx loads an OCI image index (attestations kept) into a containerd store.
        info["DriverStatus"] = [pair for pair in raw.get("DriverStatus") or []
                                if isinstance(pair, list) and pair[:1] == ["driver-type"]]
        states = [item.get("State") for item in self.labelled_containers()]
        info.update(
            Name="progon-" + self.grant.gid[:12], NCPU=max(1, math.ceil(self.grant.cpu)),
            MemTotal=self.grant.memory_bytes, Containers=len(states),
            ContainersRunning=states.count("running"), ContainersPaused=states.count("paused"),
            ContainersStopped=len(states) - states.count("running") - states.count("paused"),
            Images=len(self.visible_image_ids()), Labels=[],
        )
        return Reply(200, info)

    def events(self):
        return Forward("GET", self.upstream("/events", self.scoped_query()), long_lived=True)

    # -------------------------------------------------------- containers

    def containers_list(self):
        items = self.docker.json("GET", self.upstream("/containers/json", self.scoped_query("containers")))
        shown = []
        for item in items:
            if not self.grant.owns(item.get("Labels")):
                continue
            requested = None
            if any(isinstance(mount, dict) and mount.get("Name") in self.bind_volume_bases()
                   for mount in item.get("Mounts") or []):
                # A list entry has no HostConfig.Mounts, so no subpath of a workdir bind: inspect has it.
                inspected = self.docker.get_or_none(f"/containers/{quote(item.get('Id', ''))}/json")
                if not isinstance(inspected, dict):
                    continue  # removed since the list: the entry is stale
                requested = (inspected.get("HostConfig") or {}).get("Mounts") or []
            shown.append(self.present_container(item, requested))
        return Reply(200, shown)

    def container(self, ref, tail):
        method, tail = self.request.method, tail or ""
        if (method, tail) not in _CONTAINER_ENDPOINTS:
            raise _refuse("unsupported_endpoint", f"Container endpoint denied: {method} {tail or '/'}", EXIT_STATE,
                          http_status=403)
        container = self.owned_container(ref)
        cid = container["Id"]
        query = self.request.query
        state = container.get("State") or {}
        if method == "GET" and tail == "/json":
            return Reply(200, self.present_container(container))
        if method == "GET" and tail in ("/logs", "/stats", "/top", "/changes"):
            follow = (tail == "/logs" and self.request.one("follow", "0").lower() in ("1", "true")) or (
                tail == "/stats" and self.request.one("stream", "1").lower() not in ("0", "false"))
            return Forward("GET", self.upstream(f"/containers/{cid}{tail}"), long_lived=follow)
        if tail == "/archive" and method in ("GET", "HEAD", "PUT"):
            return Forward(method, self.upstream(f"/containers/{cid}/archive"), self.request.body,
                           "application/x-tar" if method == "PUT" else None)
        if method == "POST" and tail in ("/wait", "/attach", "/resize"):
            return Forward("POST", self.upstream(f"/containers/{cid}{tail}"), self.request.body,
                           "application/json" if self.request.body else None, long_lived=tail != "/resize")
        if method == "POST" and tail == "/exec":
            return self.exec_create(container)
        if cid == self.grant.run_container and (method in ("POST", "DELETE")):
            raise _refuse("runner_protected", "The run container is managed by the server", EXIT_OWNERSHIP)
        if method == "POST" and tail in ("/start", "/restart"):
            # The whole start or restart under the budget lock: a restart stops the container for a moment, and a
            # create or build in that gap would take its room. Its caps count against the others, read now.
            with self.broker.budget_lock:
                current = self.docker.get_or_none(f"/containers/{cid}/json")
                current_state = (current or {}).get("State") or {}
                if tail == "/restart" or not (current_state.get("Running") or current_state.get("Paused")):
                    host = (current or container).get("HostConfig") or {}
                    self.check_budget(host.get("NanoCpus") or 0, int(host.get("Memory") or 0), exclude=cid)
                return self.changed(self.call("POST", f"/containers/{cid}{tail}", timeout=LIFECYCLE_TIMEOUT))
        if method == "POST" and tail in ("/stop", "/kill", "/pause", "/unpause"):
            if tail in ("/pause", "/unpause") and query:
                raise _refuse("invalid_request", "pause/unpause take no options")
            return self.changed(self.call("POST", f"/containers/{cid}{tail}", timeout=LIFECYCLE_TIMEOUT))
        if method == "DELETE" and tail == "":
            self.keep_state(container)
            reply = self.changed(self.call("DELETE", f"/containers/{cid}", timeout=LIFECYCLE_TIMEOUT))
            if reply.status < 400 and cid in self.container_images():
                try:
                    store.forget_container_image(self.root, self.grant.gid, cid)
                except Exception:
                    logging.getLogger("progon.broker").exception("container image reference not dropped")
            return reply
        if method == "POST" and tail == "/rename":
            name = self.actual(self.request.one("name"))
            return self.call("POST", f"/containers/{cid}/rename", query={"name": name})
        raise _refuse("unsupported_endpoint", f"Container endpoint denied: {method} {tail or '/'}", EXIT_STATE,
                      http_status=403)

    def changed(self, reply):
        if reply.status < 400:
            self.broker.on_change()
        return reply

    def exec_create(self, container):
        """Exec in an owned container as any user (`uid[:gid]` or `name[:group]`): root exec and a container
        created with any `User` are allowed already, so another user adds no power. Privileged exec and
        added capabilities stay refused."""
        body = self.request.json()
        if body.get("Privileged") or body.get("CapAdd"):
            raise _refuse("unsafe_exec", "Privileged exec is refused", EXIT_OWNERSHIP)
        user = body.get("User")
        if user not in (None, "") and (not isinstance(user, str) or not _EXEC_USER.fullmatch(user)):
            raise _refuse("invalid_exec_user", "Exec user must be uid[:gid] or name[:group]")
        return self.call("POST", f"/containers/{container['Id']}/exec", body, query={})

    def exec_action(self, ref, action):
        if not re.fullmatch(r"[0-9a-f]{12,64}", ref):
            raise not_found("exec")
        instance = self.docker.get_or_none(f"/exec/{ref}/json")
        if not isinstance(instance, dict):
            raise not_found("exec")
        self.owned_container(instance.get("ContainerID", ""))
        body = self.request.body if self.request.method == "POST" else b""
        return Forward(self.request.method, self.upstream(f"/exec/{ref}/{action}"), body,
                       "application/json" if body else None, long_lived=action == "start")

    def container_create(self):
        return container_create(self)

    # -------------------------------------------------------- images

    def images_list(self):
        # A `reference` filter never reaches the daemon: it would match the names the answer leaves out (a key
        # image's), so whether a visible image came back would tell them. It is applied here, to the names shown.
        query = {k: list(v) for k, v in self.request.query.items()}
        patterns = None
        if "filters" in query:
            filters = _parse_filters(query)
            patterns = filters.pop("reference", None)
            for pattern in patterns or ():
                try:
                    _path_match(pattern, "")
                except ValueError:
                    raise _refuse("invalid_filters", "Invalid reference filter",
                                  details={"pattern": pattern[:128]}) from None
            if filters:
                query["filters"] = [json.dumps(filters)]
            else:
                del query["filters"]
        visible = self.visible_image_ids()
        items = self.docker.json("GET", self.upstream("/images/json", query))
        shown = [self.present_image(item) for item in items if item.get("Id") in visible]
        if patterns is not None:
            shown = [image for image in (_with_matching_references(item, patterns) for item in shown) if image]
        return Reply(200, shown)

    def image_inspect(self, ref):
        _, image = self.resolve_image(ref)
        return Reply(200, self.present_image(image))

    SAVE_MAX_NAMES = 16

    def images_save(self):
        """`docker image save`: an archive of images this grant can see. Only `names` and `platform`."""
        self._refuse_save_options({"names", "platform"})
        names = self.request.query.get("names") or []
        if not names or len(names) > self.SAVE_MAX_NAMES:
            raise _refuse("invalid_image", "Name 1..%d images to save" % self.SAVE_MAX_NAMES)
        return self.save(names)

    def image_save_one(self, ref):
        self._refuse_save_options({"platform"})
        return self.save([ref])

    def _refuse_save_options(self, allowed):
        extra = sorted(set(self.request.query) - allowed)
        if extra:
            raise _refuse("unsupported_save_option", "Unsupported image save option", EXIT_USAGE,
                          details={"option": extra[0][:64]})

    def save(self, names):
        """The daemon's archive of `names`, saved as the grant's references with the `platform` asked for (the VM's
        only platform, linux/amd64), at API v1.48 when the caller's version is older. The archive goes on with no name
        of a key image and none of another grant's namespace in `manifest.json`, `index.json` and `repositories`
        (`_filtered_archive`); every blob, the image's config among them, is passed on as the daemon wrote it."""
        platforms = self.request.query.get("platform") or []
        if len(platforms) > 1:
            raise _refuse("unsupported_image_platform", "Save one platform: linux/amd64", EXIT_USAGE)
        platforms = [_check_save_platform(platform) for platform in platforms]
        actual = []
        for name in names:
            reference, _ = self.resolve_image(name)  # not_found for an image the grant cannot see
            if reference not in actual:
                actual.append(reference)
        query = {"names": actual}
        version = self.request.version
        if platforms:
            self.require_api(SAVE_PLATFORM_API, "28.0", "image save --platform")
            query["platform"] = platforms
            if _api_older(version, SAVE_PLATFORM_API):
                version = "/v%d.%d" % SAVE_PLATFORM_API  # the daemon ignores or refuses the option at an older version
        path = version + "/images/get?" + urllib.parse.urlencode(query, doseq=True)
        broker, gid = self.broker, self.grant.gid

        def ended():
            try:
                if broker.grant().active:
                    return None
            except BrokerError:
                pass
            return "grant_closed"

        def grant_closed():
            return _refuse("grant_closed", "The grant ended while its image archive was sent", EXIT_STATE)

        @contextlib.contextmanager
        def prepare():
            if ended():
                raise grant_closed()
            # The daemon may gather the archive before sending any bytes. The grant's end interrupts this wait
            # as well as an interrupted body's read. Keep read timeout separate from the bounded connection setup.
            with SocketWatch(ended, SAVE_CHECK_SECONDS) as watch, contextlib.ExitStack() as stack:
                try:
                    connection, response = self.docker.open_stream("GET", path, None, "application/json", None,
                                                                   opened=watch.attach)
                    stack.callback(connection.close)
                    stack.callback(response.close)
                    if watch.reason:
                        raise grant_closed()
                    if response.status != 200:
                        raw = response.read(imageload.MAX_JSON_BYTES)
                        try:
                            value = json.loads(raw)
                        except ValueError:
                            value = raw.decode("utf-8", errors="replace")
                        raise DockerError(response.status, error_message(value, response.status))

                    def produce(write):
                        _filtered_archive(_DaemonArchive(response), write, lambda name: _hidden_name(name, gid))
                        if watch.reason:
                            raise grant_closed()

                    yield produce
                except (OSError, http.client.HTTPException, _ArchiveBroken, tarfile.TarError) as error:
                    if watch.reason:
                        raise grant_closed() from None
                    if isinstance(error, (_ArchiveBroken, tarfile.TarError)):
                        raise _refuse("broker_error", f"The daemon's image archive could not be passed on: {error}",
                                      EXIT_INFRASTRUCTURE, details={"side": "daemon"}) from None
                    raise

        return Stream(content_type="application/x-tar", chunked=True, prepare=prepare)

    def image_load(self):
        """`docker load` and `docker buildx build --load`: the archive's images become the grant's (imageload.py).

        The body is spooled and checked before anything reaches the daemon (a refusal is an HTTP error); the load
        then streams the daemon-like answer: `Loaded image: <name>` per named image, `Loaded image ID: <id>` per
        image without a name, or the error.
        """
        extra = sorted(set(self.request.query) - {"quiet"})
        if extra:
            raise _refuse("unsupported_load_option", "Unsupported image load option", details={"option": extra[0][:64]})
        root, grant, native = self.root, self.grant, self.broker.native
        body = self.request.stream if self.request.stream is not None else _BytesReader(self.request.body)

        def budget_left():
            return grant.disk_bytes - directory_bytes(workdir(root, grant.gid))

        # The ordinary threshold, before the first byte of the body is read: short of it, eviction first, else
        # insufficient_disk. While the body arrives the same threshold is watched (short of it, the root's build cache
        # goes first); the spool's own bytes are the grant's budget, so they are counted back.
        preparation.admit_disk(root, grant, native)
        required = preparation.disk_required(grant)

        def room(spooled):
            spooled = min(spooled, grant.disk_bytes)
            free = native.disk_free(root)
            if free + spooled < required:  # the root's build cache goes before the refusal, as at admission
                preparation.reclaim_build_cache(root, grant.gid, native.store_docker(), os.stat(root).st_dev,
                                                lambda: native.disk_free(root) + spooled, required,
                                                wait_seconds=preparation.RECLAIM_WAIT_SECONDS,
                                                image_directory=preparation.configured_image_directory(root))
                free = native.disk_free(root)
            if free + spooled < required:
                raise preparation.refused_for_disk(root, grant.gid, native, preparation.short_of_disk(free, required))

        archive = imageload.receive(root, grant.gid, body, budget_left, room)
        try:
            # A name of the repository of key images, in any spelling the archive gives it, loads nothing.
            _refuse_reserved([name for image in archive.images for name in image.requested]
                             + [(image.descriptor.get("annotations") or {}).get(key) for image in archive.images
                                for key in (imageload.NAME_ANNOTATION, imageload.REF_ANNOTATION)]
                             + [tag for entry in archive.manifest or () for tag in entry.get("RepoTags") or ()])
        except BrokerError:
            archive.discard()
            raise
        # An archive `docker save` wrote names the images by the grant's own tags: load them under the names the
        # run gave those tags (also names it has untagged since).
        names = preparation.tag_names(root, grant.gid)
        namespace = image_namespace(grant.gid) + "/"
        for image in archive.images:
            image.requested = [alias for name in image.requested
                               for alias in (names.get(name, []) if name.startswith(namespace) else [name])]
        request = f"{self.request.method} {self.request.route}"

        def produce(write):
            try:
                result = preparation.load(root, grant, archive, native=native)
            except BrokerError as error:
                record_event(root, grant.gid, "broker_refusal", error.code, error.http_status,
                             f"{request}: {error.message}", details=error.details)
                write(_json_line({"error": f"{error.code}: {error.message}",
                                  "errorDetail": {"message": f"{error.code}: {error.message}"}}))
                return
            finally:
                archive.discard()
            for image in result["images"]:
                line = (f"Loaded image: {image['requested'][0]}\n" if image["requested"]
                        else f"Loaded image ID: {image['id']}\n")
                write(_json_line({"stream": line}))

        return Stream(produce)

    def image_pull(self):
        _refuse_reserved(self.request.query.get("fromImage", []))
        _check_registry_auth(self.request.headers, ("x-registry-auth",))
        if self.request.headers.get("x-registry-config"):
            raise _refuse("registry_auth_refused", "Registry credentials are provider-managed", EXIT_OWNERSHIP)
        if self.request.body.strip() not in (b"", b"null", b"{}"):
            raise _refuse("invalid_pull", "Pull takes no request body")
        reference = preparation.reference_from_query(self.request.query)
        root, grant, native = self.root, self.grant, self.broker.native
        request = f"{self.request.method} {self.request.route}"

        def produce(write):
            write(_json_line({"status": f"Pulling from {reference}"}))
            try:
                result = preparation.pull(root, grant, reference, native=native)
            except BrokerError as error:
                # The stream already answered 200: keep the refusal in the grant's diagnostics as well.
                record_event(root, grant.gid, "broker_refusal", error.code, error.http_status,
                             f"{request}: {error.message}", details=error.details)
                write(_json_line({"error": f"{error.code}: {error.message}",
                                  "errorDetail": {"message": f"{error.code}: {error.message}"}}))
                return
            if result.get("repo_digest"):
                write(_json_line({"status": "Digest: %s" % result["repo_digest"].rsplit("@", 1)[-1]}))
            if result.get("check_failed"):
                # the registry could not be asked: the image the VM has is the grant's, and the stream says so
                write(_json_line({"status": "Status: Using the image this VM has for %s: its registry could not be "
                                            "checked (check_failed: %s)" % (reference, result["check_failed"])}))
                record_event(root, grant.gid, "image_check_failed", result["check_failed"], None,
                             f"{request}: {reference}")
            else:
                outcome = "Downloaded newer image for" if result["pulled"] else "Image is up to date for"
                write(_json_line({"status": f"Status: {outcome} {reference}"}))

        return Stream(produce)

    def image_build(self):
        _refuse_reserved(self.request.query.get("t", []))
        _check_registry_auth(self.request.headers, ("x-registry-auth", "x-registry-config"))
        options = preparation.parse_build_query(self.request.query)
        context = self.request.body
        files = preparation.validate_context(context, min(preparation.MAX_BUILD_UNPACKED, self.grant.disk_bytes))
        if options.dockerfile not in files:
            raise preparation.PreparationError("invalid_build_context", "Dockerfile is not in the build context",
                                               EXIT_USAGE, details={"rule": "dockerfile_missing"})
        preparation.refuse_reserved_labels(context, options.dockerfile)
        network = None if options.network_none else self.default_network()["Name"]
        root, grant, native, budget = self.root, self.grant, self.broker.native, self.broker.budget_lock
        request = f"{self.request.method} {self.request.route}"

        def caps():
            used_cpu, used_memory = self.used_caps()
            return preparation.build_caps(grant.cpu, grant.memory_bytes, used_cpu, used_memory)

        def produce(write):
            kept = _Tail(QUIET_OUTPUT) if options.quiet else None
            try:
                result = preparation.build(root, grant, context, options, native=native, caps=caps, network=network,
                                           on_output=write if kept is None else kept.add, budget=budget)
            except BrokerError as error:
                if kept is not None:
                    for chunk in kept.chunks:
                        write(chunk)
                # The stream already answered 200: keep the failure in the grant's diagnostics as well.
                record_event(root, grant.gid, "broker_refusal", error.code, error.http_status,
                             f"{request}: {error.message}", details=error.details)
                write(_json_line({"error": f"{error.code}: {error.message}",
                                  "errorDetail": {"message": f"{error.code}: {error.message}"}}))
                return
            if options.quiet:  # as the daemon answers `q=1`: the id alone (`aux` is what the docker shim reads)
                write(_json_line({"stream": result["image_id"] + "\n"}))
            write(_json_line({"aux": {"ID": result["image_id"]}}))
            for tag in () if options.quiet else options.tags:
                write(_json_line({"stream": f"Successfully tagged {tag}\n"}))

        return Stream(produce)

    def image_commit(self):
        query = self.request.query
        if set(query) - {"container", "repo", "tag", "comment", "author", "pause", "changes"}:
            raise _refuse("unsupported_commit", "Unsupported commit option")
        if any(value for value in query.get("changes", [])) or self.request.body.strip() not in (b"", b"null", b"{}"):
            raise _refuse("unsupported_commit", "Commit changes and configuration are refused")
        _refuse_reserved(query.get("repo", []))
        container = self.owned_container(self.request.one("container"))
        repo, tag = self.request.one("repo"), self.request.one("tag")
        if repo and not re.fullmatch(r"[a-z0-9][a-z0-9._/:-]{0,199}", repo):
            raise _refuse("invalid_image", "Unsafe commit repository")
        if tag and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
            raise _refuse("invalid_image", "Unsafe commit tag")
        comment, author = self.request.one("comment"), self.request.one("author")
        if len(comment) > 256 or len(author) > 128:
            raise _refuse("unsupported_commit", "Commit comment and author must be short")
        pause = self.request.one("pause", "1").lower() not in ("0", "false")
        requested = (repo + (":" + tag if tag else ":latest")) if repo else ""
        result = preparation.commit(self.root, self.grant, container["Id"], requested=requested, pause=pause,
                                    comment=comment, author=author, native=self.broker.native)
        return Reply(201, {"Id": result["image_id"]})

    def image_delete(self, ref):
        _refuse_reserved([ref])
        if self.request.one("force", "0").lower() not in ("0", "false"):
            raise _refuse("unsafe_image_delete", "Forced image removal is refused", EXIT_OWNERSHIP)
        # One removal of the grant at a time: each reads the names, asks the daemon, then drops the bindings it read.
        with self.broker.alias_lock:
            return self.remove_image(ref)

    def remove_image(self, ref):
        bindings = preparation.image_bindings(self.root, self.grant.gid)
        if ref in bindings:
            tag = bindings[ref]["tag"]
            gone = False
            if not any(name != ref and other["tag"] == tag for name, other in bindings.items()):
                # Its last name: the grant-local tag goes first, and the name only once the daemon removed it. Never
                # pruning: an untagged parent of the grant's image may be another's, whatever the caller asked.
                image = self.docker.get_or_none(f"/images/{quote(tag)}/json") or {}
                status, _ = self.docker.call("DELETE", f"/images/{quote(tag)}?noprune=1")
                if status == 409:  # a container uses the image
                    return self.in_use(ref, image.get("Id"), by_name=True)
                if status >= 400 and status != 404:
                    raise DockerError(status, "image removal failed")
                gone = self.image_gone(image.get("Id"))
            # That binding, not the name: a build or load of the grant may have given the name again meanwhile.
            preparation.remove_alias(self.root, self.grant.gid, ref, bindings[ref]["job_id"])
            return Reply(200, [{"Untagged": ref}] + ([{"Deleted": image["Id"]}] if gone else []))
        _, image = self.resolve_image(ref)
        if _names_by_id(ref, image):
            return self.delete_own_image(image)
        raise _refuse("shared_image", "Shared cached images cannot be removed", EXIT_OWNERSHIP, http_status=409)

    def delete_own_image(self, image):
        """`docker rmi <id>` of the grant's own image (built, committed or loaded), unforced, answered as Docker answers
        it: the image goes with the one name the run sees on it, which is untagged; several names, or a container of
        it, are Docker's conflict and nothing changes. The daemon removes the grant-local tags (`noprune=1`), never the
        image by id (not even one with no tag of the grant): another grant's tag of the same image stays. Any other
        image is not the grant's to remove."""
        image_id = image["Id"]
        namespace = image_namespace(self.grant.gid) + "/"
        tags = [tag for tag in image.get("RepoTags") or () if isinstance(tag, str)]
        local = [tag for tag in tags if tag.startswith(namespace)]
        shared = [tag for tag in tags if not _GRANT_TAG.match(tag) and not imagestore.is_reserved(tag)]
        if not local and image_id not in preparation.made_image_ids(self.root, self.grant.gid):
            raise _refuse("shared_image", "Shared cached images cannot be removed", EXIT_OWNERSHIP, http_status=409)
        if not local:
            # The grant's image without a tag of the grant: never removed by its id. Docker has no conditional
            # removal, so a reference another grant or a pull puts on it between a check and the removal would go
            # with it. A conflict like Docker's, no refusal; whatever still names it keeps it, and the server's
            # cleanup of the grant takes what is left of the grant's own.
            return Reply(409, {"message": f"conflict: unable to delete {image_id.removeprefix('sha256:')[:12]} (must "
                                          "be forced) - image has no name of this run's to remove"})
        bindings = preparation.image_bindings(self.root, self.grant.gid)
        names = [name for name, binding in bindings.items() if binding["tag"] in local]
        short = image_id.removeprefix("sha256:")[:12]
        if len(names) + len(shared) > 1:
            return Reply(409, {"message": f"conflict: unable to delete {short} (must be forced) - image is referenced "
                                          "in multiple repositories"})
        if shared:
            raise _refuse("shared_image", "Shared cached images cannot be removed", EXIT_OWNERSHIP, http_status=409)
        if any(item.get("ImageID") == image_id for item in self.held_containers()):
            return self.in_use(short, image_id, by_name=False)
        # Never pruning: an untagged parent of the grant's image may be another's, whatever the caller asked.
        removed = []
        for target in local:
            status, _ = self.docker.call("DELETE", f"/images/{quote(target)}?noprune=1")
            if status == 404:
                removed.append(target)
                continue
            if status >= 400:
                # Another grant's container uses the image (409): the daemon refused its last tag. The names of the
                # tags removed before it went with them.
                self.drop_bindings({name: bindings[name] for name in names if bindings[name]["tag"] in removed})
                if status == 409:
                    return self.in_use(short, image_id, by_name=False)
                raise DockerError(status, "image removal failed")
            removed.append(target)
        self.drop_bindings({name: bindings[name] for name in names})
        deleted = self.image_gone(image_id)
        return Reply(200, [{"Untagged": name} for name in names] + ([{"Deleted": image_id}] if deleted else []))

    def drop_bindings(self, bindings):
        """Drop each binding read before the removal (its job's), never a name given again since."""
        for name, binding in bindings.items():
            preparation.remove_alias(self.root, self.grant.gid, name, binding["job_id"])

    def in_use(self, subject, image_id, by_name):
        """Docker's 409 for a removal of an image a container uses, told from what the grant sees: its own container
        by its id (12), as Docker names it; another grant's container, which the daemon names, never."""
        short = str(image_id or "").removeprefix("sha256:")[:12]
        users = [item for item in self.held_containers() if image_id and item.get("ImageID") == image_id]
        running = [item for item in users if item.get("State") in ("running", "paused", "restarting")]
        if not users:
            message = f"conflict: unable to delete {subject} (must be forced) - image is being used by a container"
        elif by_name:
            message = (f"conflict: unable to delete {subject} (must be forced) - container "
                       f"{(running or users)[0]['Id'][:12]} is using its referenced image {short}")
        else:
            kind, forced = ("running", "cannot") if running else ("stopped", "must")
            message = (f"conflict: unable to delete {subject} ({forced} be forced) - image is being used by {kind} "
                       f"container {(running or users)[0]['Id'][:12]}")
        return Reply(409, {"message": message})

    def image_gone(self, image_id):
        """Whether the daemon no longer has the image `image_id`: the answer's `Deleted` is what an inspect after the
        removal finds, not what the removal's answer said."""
        return isinstance(image_id, str) and bool(image_id) and self.docker.get_or_none(
            f"/images/{quote(image_id)}/json") is None

    # -------------------------------------------------------- networks

    def networks_list(self):
        items = self.docker.json("GET", self.upstream("/networks", self.scoped_query("networks")))
        return Reply(200, [self.present_network(item) for item in items if self.grant.owns(item.get("Labels"))])

    def network_create(self):
        body = self.request.json()
        ipam = validated_ipam(body, self.broker.host_routes)
        labels = _user_labels(body.get("Labels"))
        payload = {"Name": self.actual(body.get("Name", "")), "Driver": "bridge",
                   "Labels": dict(labels, **self.grant.labels)}
        if ipam is not None:
            payload["IPAM"] = ipam
        if body.get("Internal") is True:
            payload["Internal"] = True  # no route out of the network: the containers on it have no egress
        status, value = self.docker.call("POST", self.upstream("/networks/create", {}), payload)
        if status >= 400:
            return Reply(status, value)
        return Reply(201, {"Id": value.get("Id"), "Warning": ""})

    def network(self, ref):
        network = self.owned_network(ref)
        if self.request.method == "GET":
            return Reply(200, self.present_network(network, as_bridge=ref == "bridge"))
        if network.get("Name") == grant_network_name(self.grant.gid) or ref == "bridge":
            raise _refuse("network_protected", "The grant network is managed by the server", EXIT_OWNERSHIP)
        return self.changed(self.call("DELETE", f"/networks/{network['Id']}"))

    def network_attach(self, ref, action):
        network = self.owned_network(ref)
        body = self.request.json()
        container = self.owned_container(body.get("Container", ""))
        if container["Id"] == self.grant.run_container:
            raise _refuse("runner_protected", "The run container's networks are managed by the server",
                          EXIT_OWNERSHIP)
        payload = {"Container": container["Id"]}
        if action == "connect":
            endpoint = body.get("EndpointConfig") or {}
            _check_endpoint(endpoint)
            aliases = endpoint.get("Aliases") or []
            logical = None if _default_bridge(ref) else self.logical_alias(container.get("Name"))
            current = _endpoint_in(container, network)
            if current is not None:
                return self.connected_already(network, current, aliases, logical, as_bridge=ref == "bridge")
            payload["EndpointConfig"] = {"Aliases": _with_alias(aliases, logical)}
        else:
            payload["Force"] = bool(body.get("Force"))
        return self.changed(self.call("POST", f"/networks/{network['Id']}/{action}", payload))

    def connected_already(self, network, endpoint, aliases, logical=None, as_bridge=False):
        """Connect of a container that already has an endpoint in the network (the broker puts a container on
        the grant network at create): success without a daemon call when the endpoint already answers to every
        requested alias. Other aliases are refused: adding them needs a disconnect and a new endpoint, which
        drops the container's connections and may change its address, so the caller decides that. The
        container's own name (`logical`) counts as known: the broker would add it, it is never asked for."""
        known = set(endpoint.get("Aliases") or []) | set(endpoint.get("DNSNames") or []) | {logical}
        missing = [alias for alias in aliases if alias not in known]
        if not missing:
            return Reply(200, None)
        name = "bridge" if as_bridge else self.shown(network.get("Name"))
        raise _refuse("already_connected",
                      f"The container is already connected to network {name}; its endpoint has no alias "
                      f"{', '.join(missing)}: disconnect it first to connect it with other aliases",
                      EXIT_STATE, http_status=409, details={"network": name, "aliases": missing})

    # -------------------------------------------------------- volumes

    def volumes_list(self):
        value = self.docker.json("GET", self.upstream("/volumes", self.scoped_query("volumes")))
        volumes = [self.present_volume(item) for item in (value or {}).get("Volumes") or []
                   if self.grant.owns(item.get("Labels"))]
        return Reply(200, {"Volumes": volumes, "Warnings": []})

    def volume_create(self):
        body = self.request.json()
        if body.get("Driver") not in (None, "", "local") or not _empty(body.get("DriverOpts")):
            raise _refuse("unsafe_volume", "Only local volumes without driver options are supported")
        name = body.get("Name") or secrets.token_hex(16)
        return Reply(201, self.present_volume(self.create_volume(name, _user_labels(body.get("Labels")))))

    def create_volume(self, name, labels=None):
        actual = self.actual(name)
        if actual[len(self.prefix):] in HIDDEN_ROLES or actual[len(self.prefix):] in BIND_VOLUMES.values():
            # The daemon answers a create of an existing name with that volume: the server's would become mountable.
            raise _refuse("reserved_name", "The volume name is reserved for the server", EXIT_OWNERSHIP,
                          details={"name": name})
        payload = {"Name": actual, "Driver": "local", "Labels": dict(labels or {}, **self.grant.labels)}
        return self.docker.json("POST", "/volumes/create", payload)

    def volume(self, ref):
        volume = self.lookup("volumes", ref)
        if self.request.method == "GET":
            return Reply(200, self.present_volume(volume))
        return self.call("DELETE", f"/volumes/{quote(volume['Name'])}")


# ---------------------------------------------------------------- create policy


def container_create(session):
    """POST /containers/create under the create policy.

    Only a missing image answers 404: the Docker CLI takes any 404 from create for "image not found" and pulls
    the image again before retrying, so a missing network, volume or container named by the request is 400.
    """
    try:
        with session.broker.budget_lock:  # the budget checks and the daemon's create, one request at a time
            return _container_create(session)
    except BrokerError as error:
        if error.http_status != 404 or getattr(error, "image_missing", False):
            raise
        raise BrokerError(error.code, f"{error.message} (named by the create request)", error.exit_code,
                          http_status=400, details=error.details) from None


def _container_create(session):
    request, grant = session.request, session.grant
    body = request.json()
    unknown = set(body) - CREATE_CONFIG_KEYS
    if unknown:
        raise _refuse("unsupported_config", "Unsupported create field", details={"field": sorted(unknown)[0][:80]})
    name, named = _container_name(request, body)
    labels = dict(_user_labels(body.get("Labels")), **grant.labels)
    host = body.get("HostConfig") or {}
    if not isinstance(host, dict):
        raise _refuse("invalid_request", "HostConfig must be an object")
    for key, value in host.items():
        if key not in HOSTCONFIG_KEYS and not _empty(value):
            raise _refuse("unsafe_hostconfig", f"HostConfig.{key} is forbidden", details={"field": key})
    for key in HOSTCONFIG_MUST_BE_EMPTY:
        if not _empty(host.get(key)):
            raise _refuse("unsafe_hostconfig", f"Custom {key} is forbidden", details={"field": key})
    if host.get("CgroupnsMode") not in (None, "", "private"):
        raise _refuse("unsafe_hostconfig", "Host cgroup namespace is forbidden", details={"field": "CgroupnsMode"})
    restart = host.get("RestartPolicy") or {}
    if not isinstance(restart, dict) or (restart.get("Name") or "no") not in ("no", "unless-stopped"):
        raise _refuse("unsafe_hostconfig", "Restart policies are forbidden", details={"field": "RestartPolicy"})
    security = _security_options(host.get("SecurityOpt"))
    requested_caps = _requested_caps(host.get("CapAdd"))
    dropped_caps = _dropped_caps(host.get("CapDrop"))
    pids = host.get("PidsLimit") or DEFAULT_PIDS
    if isinstance(pids, bool) or not isinstance(pids, int) or not PIDS_RANGE[0] <= pids <= PIDS_RANGE[1]:
        raise _refuse("invalid_pids_limit", "PidsLimit must be an integer from 32 to 2048")
    cpu, memory = session.container_caps(host)
    session.check_budget(cpu, memory)

    try:
        _, image = session.resolve_image(body.get("Image", ""), as_pulled=True)
    except BrokerError as error:
        error.image_missing = True
        raise
    image_config = image.get("Config") or {}
    root_user = (body.get("User") or image_config.get("User") or "0").split(":")[0] in ("0", "root", "")
    if requested_caps and not root_user and requested_caps != ["SYS_PTRACE"]:
        raise _refuse("unsafe_hostconfig", "SYS_CHROOT is allowed only for root containers", EXIT_OWNERSHIP,
                      details={"field": "CapAdd"})
    cap_drop, cap_add = _capabilities(dropped_caps, requested_caps)

    groups = host.get("GroupAdd") or []
    if any(str(group) != str(store.shared_gid()) for group in groups):
        raise _refuse("unsafe_group", "GroupAdd may hold only the shared group, PROGON_SHARED_GID of the runner",
                      details={"allowed": [str(store.shared_gid())]})

    network_mode, network = _network_mode(session, host.get("NetworkMode") or "default")
    endpoints = _endpoints(session, body, host, network_mode, name if named else None)
    extra_hosts = gateway.extra_hosts(host.get("ExtraHosts"), session.broker.features.get("gateway"), network)
    mounts = _mounts(session, host, body, image_config, name, root_user)
    tmpfs = host.get("Tmpfs") or {}
    if not isinstance(tmpfs, dict):
        raise _refuse("unsafe_tmpfs", "Tmpfs must be an object")
    for path, options in tmpfs.items():
        if (not isinstance(path, str) or not path.startswith("/") or not isinstance(options, str)
                or any(option.strip().startswith(("exec", "suid", "dev")) for option in options.split(","))):
            raise _refuse("unsafe_tmpfs", "tmpfs may not enable exec, suid or dev")
    exposed = dict(body.get("ExposedPorts") or {})
    bindings = host.get("PortBindings") or {}
    if host.get("PublishAllPorts"):
        bindings = dict(bindings)
        for port in list(exposed) + list(image_config.get("ExposedPorts") or {}):
            bindings.setdefault(port, [{"HostIp": "", "HostPort": ""}])
    ports = _loopback_ports(session, bindings)
    for port in ports:
        exposed.setdefault(port, {})

    session.check_budget(cpu, memory)  # again: volumes and networks were created in between
    out = {k: v for k, v in body.items() if k not in ("Name", "HostConfig", "NetworkingConfig", "Volumes")}
    # the image checked here, by its id: a tag another grant's check moves meanwhile is not what the container gets
    out["Image"] = image["Id"]
    out["Labels"] = labels
    if exposed:
        out["ExposedPorts"] = exposed
    out["HostConfig"] = {
        "NanoCpus": cpu, "Memory": memory, "MemorySwap": memory, "PidsLimit": pids,
        "Ulimits": [{"Name": "core", "Soft": 0, "Hard": 0}], "NetworkMode": network_mode, "Mounts": mounts,
        "PortBindings": ports, "AutoRemove": bool(host.get("AutoRemove")),
        "ReadonlyRootfs": bool(host.get("ReadonlyRootfs")), "Tmpfs": tmpfs,
        "ShmSize": min(host.get("ShmSize") or DEFAULT_SHM, memory), "Init": bool(host.get("Init")),
        "GroupAdd": [str(group) for group in groups], "CapDrop": cap_drop, "CapAdd": cap_add,
        "SecurityOpt": security, "RestartPolicy": {"Name": "no"},
    }
    if host.get("LogConfig"):
        out["HostConfig"]["LogConfig"] = _log_config(host["LogConfig"])
    if extra_hosts:
        out["HostConfig"]["ExtraHosts"] = extra_hosts
    if endpoints:
        out["NetworkingConfig"] = {"EndpointsConfig": endpoints}
    version = request.version
    if any((mount.get("VolumeOptions") or {}).get("Subpath") for mount in mounts) and _api_older(version, SUBPATH_API):
        version = "/v%d.%d" % SUBPATH_API  # the daemon refuses a subpath at an older version of the caller
    query = urllib.parse.urlencode({"name": session.actual(name)})
    status, value = session.docker.call("POST", f"{version}/containers/create?{query}", out)
    if status < 400 and isinstance(value, dict) and isinstance(value.get("Id"), str):
        # The reference the run gave, which list and inspect show as Docker does (`present_container`), kept by the
        # server by the container's id: never a label, which the run would see in events, filters and commits.
        try:
            store.record_container_image(session.root, grant.gid, value["Id"], body["Image"])
        except Exception:
            logging.getLogger("progon.broker").exception("container image reference not recorded")
    return Reply(status, value)


def _other_grants_ref(ref, gid):
    """Whether `ref` (a name, a tag, `repo@digest`) is in the image namespace of a grant other than `gid`."""
    name = ref.removeprefix("docker.io/")
    return bool(_GRANT_TAG.match(name)) and not name.startswith(image_namespace(gid) + "/")


def _refuse_reserved(names):
    """Refuse a change under a name of the repository of key images (`progon-image`), in any spelling Docker reads
    as it: such an image is the server's, never the run's to name, replace or remove."""
    for name in names:
        if isinstance(name, str) and imagestore.is_reserved(name):
            raise _refuse("reserved_name", f"{imagestore.REPOSITORY} is the server's repository of project images",
                          EXIT_OWNERSHIP, details={"name": name[:256]})


def _hidden_name(name, gid):
    """Whether an image archive the grant saves must not carry the name `name`: a key image's, another grant's, or
    no name at all."""
    return not isinstance(name, str) or imagestore.is_reserved(name) or _other_grants_ref(name, gid)


class _ArchiveBroken(Exception):
    """The daemon's image archive could not be read to its end, or one of its index files is not what Docker writes."""


class _DaemonArchive:
    """The daemon's answer as a tar source: a failed read is the archive broken, never the client's write."""

    def __init__(self, response):
        self.response = response

    def read(self, size=-1):
        try:
            return self.response.read(size)
        except (OSError, http.client.HTTPException) as error:
            raise _ArchiveBroken(f"reading the daemon's answer failed ({type(error).__name__})") from error


ARCHIVE_INDEX_FILES = ("manifest.json", "index.json", "repositories")
_DROP = object()


class _CountedSource:
    """A tar source that counts the bytes it has given and keeps the last of them: the tar reader stops at the first
    block it cannot take as a header (a zero block, garbage, a short or missing one) without saying which, so what
    follows the offset it stopped at is read again from here (`since`). The reader takes at most one record ahead of
    a header it reads, so keeping two records is enough; `since` never guesses past what it kept."""

    KEEP = 2 * tarfile.RECORDSIZE

    def __init__(self, source):
        self.source = source
        self.count = 0
        self._kept = []
        self._kept_bytes = 0

    def read(self, size=-1):
        data = self.source.read(size)
        if data:
            self.count += len(data)
            self._kept.append(data)
            self._kept_bytes += len(data)
            while self._kept_bytes - len(self._kept[0]) >= self.KEEP:
                self._kept_bytes -= len(self._kept.pop(0))
        return data

    def since(self, offset):
        """The bytes given from `offset` on, None when they are no longer kept."""
        first = self.count - self._kept_bytes
        if offset < first:
            return None
        return b"".join(self._kept)[offset - first:]


def _check_archive_end(source, offset):
    """The daemon's tar ends at `offset` as a tar ends: two zero blocks there, then nothing but zeros up to the end of
    the daemon's answer. Anything else (no end blocks or one, a header the tar reader could not take, the daemon's
    error written after the archive) is the archive broken."""
    rest = source.since(offset)
    if rest is None:
        raise _ArchiveBroken("the end of the daemon's archive could not be checked")
    size = 0
    while rest:
        if rest.count(0) != len(rest):
            raise _ArchiveBroken(f"the daemon's archive has more than its end blocks after offset {offset + size}")
        size += len(rest)
        rest = source.read(imageload.CHUNK)
    if size < 2 * tarfile.BLOCKSIZE:
        raise _ArchiveBroken(f"the daemon's archive ends at offset {offset + size} without its two end blocks")


def _filtered_archive(source, write, hidden):
    """Pass the tar of `docker save` from `source` to `write`, member by member in its order, with the names `hidden`
    holds out of its index files: `manifest.json` (an image's `RepoTags`), `index.json` (an image's name annotations,
    both dropped when either is hidden) and `repositories` (left out once it names nothing). Every other member, and
    an index file with nothing to hide, goes on byte for byte. The end of the archive is written only once the
    daemon's archive has ended (`_check_archive_end`): its two end blocks, then the end of its answer. A broken one
    never reaches the client as a whole archive."""
    source = _CountedSource(source)
    with tarfile.open(fileobj=source, mode="r|") as archive:
        for member in archive:
            name = posixpath.normpath(member.name)
            data = None
            if member.isreg() and name in ARCHIVE_INDEX_FILES:
                if member.size > imageload.MAX_JSON_BYTES:
                    raise _ArchiveBroken(f"{name} is larger than {imageload.MAX_JSON_BYTES} bytes")
                raw = archive.extractfile(member).read()
                data = _filtered_index_file(name, raw, hidden)
                if data is _DROP:
                    continue
                if data is None:
                    data = raw  # already read: a stream archive cannot be read twice
            info = copy.copy(member)
            if data is not None:
                info.size = len(data)
                info.pax_headers = {key: value for key, value in member.pax_headers.items() if key != "size"}
            write(info.tobuf(tarfile.PAX_FORMAT, "utf-8", "surrogateescape"))
            if not info.isreg():
                continue
            if data is not None:
                write(data)
            else:
                stream = archive.extractfile(member)
                left = member.size
                while left:
                    chunk = stream.read(min(imageload.CHUNK, left))
                    if not chunk:
                        raise _ArchiveBroken(f"{name} ends before its size")
                    write(chunk)
                    left -= len(chunk)
            if info.size % tarfile.BLOCKSIZE:
                write(b"\0" * (tarfile.BLOCKSIZE - info.size % tarfile.BLOCKSIZE))
        _check_archive_end(source, archive.offset)  # the reader's offset: the block it did not take as a header
    write(b"\0" * (2 * tarfile.BLOCKSIZE))


def _filtered_index_file(name, raw, hidden):
    """The index file `name` of a saved archive without the names `hidden` holds: its new bytes, None when nothing
    was hidden (it goes on as it is), or _DROP for a `repositories` left with no name."""
    try:
        document = json.loads(raw)
    except ValueError:
        raise _ArchiveBroken(f"{name} is not JSON") from None
    changed = False
    if name == "manifest.json":
        if not isinstance(document, list) or not all(isinstance(entry, dict) for entry in document):
            raise _ArchiveBroken("manifest.json is not a list of images")
        for entry in document:
            tags = entry.get("RepoTags")
            if tags is None:
                continue
            if not isinstance(tags, list):
                raise _ArchiveBroken("manifest.json has RepoTags that are not a list")
            kept = [tag for tag in tags if not hidden(tag)]
            if kept != tags:
                entry["RepoTags"], changed = kept, True
    elif name == "index.json":
        manifests = document.get("manifests") if isinstance(document, dict) else None
        if not isinstance(manifests, list) or not all(isinstance(entry, dict) for entry in manifests):
            raise _ArchiveBroken("index.json has no list of manifests")
        for entry in manifests:
            annotations = entry.get("annotations")
            if annotations is None:
                continue
            if not isinstance(annotations, dict):
                raise _ArchiveBroken("index.json has annotations that are not an object")
            # The containerd name is a reference; the OCI ref name is one too, or a bare tag beside the containerd name
            # (as Docker writes it), which names no repository and goes with that name: a key image's tag is its key.
            names = [annotations[imageload.NAME_ANNOTATION]] if imageload.NAME_ANNOTATION in annotations else []
            ref = annotations.get(imageload.REF_ANNOTATION)
            if imageload.REF_ANNOTATION in annotations and (not isinstance(ref, str) or any(c in ref for c in "/:@")):
                names.append(ref)
            if any(hidden(value) for value in names):
                for key in (imageload.NAME_ANNOTATION, imageload.REF_ANNOTATION):
                    annotations.pop(key, None)
                if not annotations:
                    del entry["annotations"]
                changed = True
    else:  # repositories: {repository: {tag: id}}
        if not isinstance(document, dict) or not all(isinstance(tags, dict) for tags in document.values()):
            raise _ArchiveBroken("repositories is not an object of repositories")
        kept = {}
        for repository, tags in document.items():
            names = {tag: image for tag, image in tags.items() if not hidden(f"{repository}:{tag}")}
            if names:
                kept[repository] = names
        if not kept:
            return _DROP
        if kept != document:
            document, changed = kept, True
    return json.dumps(document).encode() if changed else None


def _repository(reference):
    """The repository of a tag reference (`own:1` -> `own`, `host:5000/a/b:2` -> `host:5000/a/b`)."""
    last = reference.rsplit("/", 1)[-1]
    return reference.rsplit(":", 1)[0] if ":" in last else reference


def _parse_filters(query):
    """The `filters` of a query as {key: [values]}, from either form Docker reads: lists of strings, or the boolean
    maps Compose sends (their true keys), since the daemon rejects mixing them."""
    try:
        filters = json.loads(query.get("filters", ["{}"])[0] or "{}")
    except ValueError:
        raise _refuse("invalid_filters", "filters must be a JSON object") from None
    if not isinstance(filters, dict):
        raise _refuse("invalid_filters", "filters must be a JSON object")
    for key, value in list(filters.items()):
        if isinstance(value, dict) and all(isinstance(v, bool) for v in value.values()):
            filters[key] = [k for k, v in value.items() if v]
        elif isinstance(value, list) and all(isinstance(v, str) for v in value):
            filters[key] = list(value)
        else:
            raise _refuse("invalid_filters", "filters must hold string lists or boolean maps")
    return filters


# The parts of a Go regular expression that matter to a start anchor: quoted text, an escape, a character class (closed
# or not, so that a scan never goes back) and any other character.
_PATTERN_TOKEN = re.compile(r"\\Q.*?(?:\\E|\Z)|\\.|\[\^?\]?(?:\[:\^?\w+:\]|\\(?:.|\Z)|[^\]\\])*(?:\]|\Z)|.",
                            re.DOTALL)
_START, _NEVER = r"(?:\b)", r"[^\s\S]"


def _daemon_name_patterns(pattern, prefix, slashed):
    """The patterns that find under the daemon's names (`prefix` + name) what `pattern` finds under the caller's.

    Docker takes a `name` filter as a Go regular expression that may match anywhere in the name, and an object is
    listed when any of the patterns matches. The first pattern returned matches from the start of the caller's name,
    where a start anchor holds; the second one further on, where it never does. So neither an anchor nor plain text
    meets the prefix. In the first one an anchor is a word boundary: the prefix ends in a hyphen and a name starts with
    a letter or a digit, so it holds at the start and not inside a word (`a^b` finds no `ab`). Its limit: an anchor
    after other text and next to a hyphen or a dot (`a-^b`), which can match nothing, is taken as absent.
    The daemon matches a container as `/name` too (`slashed`): a slash is in no name, so a slash of the pattern stands
    for the start. A pattern that has the prefix is of a daemon's name, which the broker takes too, and stays.
    """
    if prefix in pattern:
        return [pattern]
    anchors = {"^", r"\A"} | ({"/", r"\/"} if slashed else set())
    tokens = _PATTERN_TOKEN.findall(pattern)
    if tokens and tokens[-1].startswith(r"\Q") and not tokens[-1].endswith(r"\E"):
        tokens[-1] += r"\E"  # quoted to the end of the pattern: what is put after it is not
    at_start, further = ("".join(anchor if token in anchors else token for token in tokens)
                         for anchor in (_START, _NEVER))
    return [f"^{prefix}(?:{at_start})", f"^{prefix}.+(?:{further})"]


def _with_matching_references(image, patterns):
    """The image as Docker lists it under the `reference` filter `patterns`: only the tags and digest references some
    pattern matches, None when none does (Docker leaves such an image out, though it has no name at all)."""
    image = dict(image)
    image["RepoTags"] = [tag for tag in image.get("RepoTags") or [] if _reference_matches(patterns, tag)]
    digests = [ref for ref in image.get("RepoDigests") or [] if _reference_matches(patterns, ref)]
    if not image["RepoTags"] and not digests:
        return None
    if "RepoDigests" in image:
        image["RepoDigests"] = digests
    return image


def _reference_matches(patterns, name):
    """Whether a pattern of a `reference` filter matches the image name `name`, as the daemon matches one: Go's
    `path.Match` against the familiar name with its tag or digest, the familiar name, the full name with its tag or
    digest (`:latest` when it has neither) and the full name. A name that is no reference matches nothing."""
    try:
        domain, path, tag, digest = dockerfile.split_reference(name)
    except ValueError:
        return False
    full = domain + "/" + "/".join(path)
    if domain != "docker.io":
        familiar = full
    elif len(path) == 2 and path[0] == "library":
        familiar = path[1]
    else:
        familiar = "/".join(path)
    suffix = (":" + tag if tag else "") + ("@" + digest if digest else "")
    targets = (familiar + suffix, familiar, full + (suffix or ":latest"), full)
    return any(_path_match(pattern, target) for pattern in patterns for target in targets)


def _path_match(pattern, name):
    """Go's `path.Match`: `*` any run of characters but `/`, `?` one character but `/`, `[...]` a class (`^` negates
    it, `a-z` a range), `\\` escapes the next character. ValueError for a malformed pattern, whether it matches or
    not."""
    while pattern:
        star, chunk, pattern = _scan_chunk(pattern)
        if star and not chunk:
            return "/" not in name  # a trailing `*` matches the rest unless it has a `/`
        rest, matched = _match_chunk(chunk, name)
        if matched and (not rest or pattern):
            name = rest
            continue
        if star:
            skipped = False
            for i in range(len(name)):
                if name[i] == "/":
                    break
                rest, matched = _match_chunk(chunk, name[i + 1:])
                if matched and not (not pattern and rest):
                    name, skipped = rest, True
                    break
            if skipped:
                continue
        while pattern:  # no match: the rest of the pattern must still be well formed
            _, chunk, pattern = _scan_chunk(pattern)
            _match_chunk(chunk, "")
        return False
    return not name


def _scan_chunk(pattern):
    """(leading star, the chunk up to the next `*` outside a class, the rest), as Go's `path.scanChunk`."""
    star = False
    while pattern.startswith("*"):
        pattern, star = pattern[1:], True
    in_range, i = False, 0
    while i < len(pattern):
        char = pattern[i]
        if char == "\\":
            if i + 1 < len(pattern):
                i += 1
        elif char == "[":
            in_range = True
        elif char == "]":
            in_range = False
        elif char == "*" and not in_range:
            break
        i += 1
    return star, pattern[:i], pattern[i:]


def _match_chunk(chunk, text):
    """(the rest of `text`, whether `chunk` matched its start), as Go's `path.matchChunk`: a failed match still reads
    the whole chunk, so a malformed one raises ValueError."""
    failed = False
    while chunk:
        if not failed and not text:
            failed = True
        head = chunk[0]
        if head == "[":
            char = ""
            if not failed:
                char, text = text[0], text[1:]
            chunk = chunk[1:]
            negated = chunk.startswith("^")
            if negated:
                chunk = chunk[1:]
            matched, ranges = False, 0
            while True:
                if chunk.startswith("]") and ranges > 0:
                    chunk = chunk[1:]
                    break
                low, chunk = _class_char(chunk)
                high = low
                if chunk[0] == "-":
                    high, chunk = _class_char(chunk[1:])
                if not failed and low <= char <= high:
                    matched = True
                ranges += 1
            if matched == negated:
                failed = True
        elif head == "?":
            if not failed:
                if text[0] == "/":
                    failed = True
                text = text[1:]
            chunk = chunk[1:]
        else:
            if head == "\\":
                chunk = chunk[1:]
                if not chunk:
                    raise ValueError("bad pattern")
            if not failed:
                if chunk[0] != text[0]:
                    failed = True
                text = text[1:]
            chunk = chunk[1:]
    return ("", False) if failed else (text, True)


def _class_char(chunk):
    """(a character of a class, escaped or not, the rest of the chunk), as Go's `path.getEsc`."""
    if not chunk or chunk[0] in "-]":
        raise ValueError("bad pattern")
    if chunk[0] == "\\":
        chunk = chunk[1:]
        if not chunk:
            raise ValueError("bad pattern")
    char, rest = chunk[0], chunk[1:]
    if not rest:
        raise ValueError("bad pattern")
    return char, rest


def _names_by_id(ref, image):
    """Whether `ref` named the image by its id, as Docker takes it: the id, without `sha256:` too, or a prefix of it,
    unless the image has a tag of that name (Docker looks a reference up as a name first)."""
    digits = ref.removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{1,64}", digits) or not str(image.get("Id", "")).removeprefix(
            "sha256:").startswith(digits):
        return False
    return not any(tag in (ref, ref + ":latest") for tag in image.get("RepoTags") or ())


def _clean_target(target):
    """A mount target as the daemon reports it in `Mounts[].Destination`, cleaned like Go's `path.Clean`
    (`/data/` and `//data` → `/data`; `posixpath.normpath` keeps exactly two leading slashes)."""
    if not isinstance(target, str) or not target:
        return target
    cleaned = posixpath.normpath(target)
    return "/" + cleaned.lstrip("/") if cleaned.startswith("/") else cleaned


def _check_save_platform(value):
    """A save's `platform`: an OCI platform in JSON (`{"architecture":"amd64","os":"linux"}` from
    `docker image save --platform linux/amd64`) naming linux/amd64, the platform of every image on the VM. Returns
    it as the broker sends it to the daemon: the canonical JSON of what it checked, never the caller's text."""
    def unique(pairs):
        keys = [key for key, _ in pairs]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate key")
        return dict(pairs)

    try:
        platform = json.loads(value, object_pairs_hook=unique)
    except ValueError:
        platform = None
    invalid = not isinstance(platform, dict) or not set(platform) <= OCI_PLATFORM_KEYS or any(
        not isinstance(item, list if key == "os.features" else str) for key, item in platform.items())
    if not invalid and "os.features" in platform:
        invalid = not all(isinstance(feature, str) for feature in platform["os.features"])
    if invalid:
        raise _refuse("invalid_platform", "platform must be a JSON-encoded OCI platform", EXIT_USAGE,
                      details={"platform": str(value)[:64]})
    named = {key: item for key, item in platform.items() if item not in ("", [])}
    if named != SAVE_PLATFORM:
        raise _refuse("unsupported_image_platform", "Only linux/amd64 images are supported", EXIT_USAGE,
                      details={"platform": str(value)[:64]})
    return json.dumps(SAVE_PLATFORM, sort_keys=True, separators=(",", ":"))


def _api_older(version, wanted):
    """Whether a request's API version prefix (`/v1.43`; empty: the daemon's own) is older than `wanted`."""
    match = re.fullmatch(r"/v([0-9]+)\.([0-9]+)", version or "")
    return bool(match) and (int(match.group(1)), int(match.group(2))) < wanted


def _container_name(request, body):
    names = request.query.get("name", [])
    if len(names) > 1:
        raise _refuse("invalid_name", "Pass one container name")
    body_name = body.get("Name")
    if body_name not in (None, ""):
        if names and names != [body_name]:
            raise _refuse("invalid_name", "Body and query container names conflict")
        names = [body_name]
    named = bool(names and names[0])
    name = names[0] if named else secrets.token_hex(6)
    if not isinstance(name, str) or not _VALID_NAME.fullmatch(name.lstrip("/")):
        raise _refuse("invalid_name", "Names must match [A-Za-z0-9][A-Za-z0-9_.-]*")
    return name.lstrip("/"), named


def _security_options(value):
    """The SecurityOpt sent to the daemon: no-new-privileges unless the caller opts out of it with
    `no-new-privileges=false` (or the CLI's older `no-new-privileges:false`), which is then passed on so a
    daemon default cannot turn it back on (setuid binaries such as sudo work). `label=disable` may be added;
    anything else, or an option given twice, is refused."""
    items = [] if value is None else value
    chosen = ([SECURITY_OPT_CHOICES.get(item) for item in items if isinstance(item, str)]
              if isinstance(items, list) else [None])
    if len(chosen) != len(items) or None in chosen or len(set(chosen)) != len(chosen):
        raise _refuse("unsafe_hostconfig", "SecurityOpt permits only label=disable and no-new-privileges=false",
                      EXIT_OWNERSHIP, details={"field": "SecurityOpt"})
    privileges = "no-new-privileges=false" if "new_privileges" in chosen else "no-new-privileges"
    return [privileges] + (["label=disable"] if "label" in chosen else [])


def _capabilities(dropped, added):
    """(CapDrop, CapAdd) for the daemon. The container gets BASE_CAPS minus what the request drops (`ALL`: all of
    them), plus the extras it may add, and CapAdd holds only those extras: the base set is what is left of the
    daemon's built-in set after CapDrop (`DAEMON_DEFAULT_CAPS`)."""
    if dropped == "ALL":
        return ["ALL"], added or None
    effective = (set(BASE_CAPS) - dropped) | set(added)
    return [cap for cap in DAEMON_DEFAULT_CAPS if cap not in effective], added or None


def _dropped_caps(value):
    """The capabilities a request drops: "ALL" or a set of names (case and the CAP_ prefix as Docker takes them)."""
    if value in (None, []):
        return set()
    if not isinstance(value, list) or len(value) > len(LINUX_CAPS) + 1:
        raise _refuse("unsafe_hostconfig", "CapDrop must list capabilities", details={"field": "CapDrop"})
    names = set()
    for item in value:
        canonical = item.upper().removeprefix("CAP_") if isinstance(item, str) else None
        if canonical != "ALL" and canonical not in LINUX_CAPS:
            raise _refuse("unsafe_hostconfig", "CapDrop names an unknown capability", details={"field": "CapDrop"})
        names.add(canonical)
    return "ALL" if "ALL" in names else names


def _requested_caps(value):
    if value in (None, []):
        return []
    if not isinstance(value, list) or len(value) > 2:
        raise _refuse("unsafe_hostconfig", "CapAdd permits only SYS_CHROOT and SYS_PTRACE", EXIT_OWNERSHIP,
                      details={"field": "CapAdd"})
    chosen = []
    for item in value:
        canonical = item.upper().removeprefix("CAP_") if isinstance(item, str) else item
        if canonical not in ROOT_EXTRA_CAPS or canonical in chosen:
            raise _refuse("unsafe_hostconfig", "CapAdd permits only SYS_CHROOT and SYS_PTRACE", EXIT_OWNERSHIP,
                          details={"field": "CapAdd"})
        chosen.append(canonical)
    return chosen


def _log_config(value):
    if not isinstance(value, dict) or value.get("Type") not in (None, "", "json-file", "local", "none"):
        raise _refuse("unsafe_hostconfig", "Only local log drivers are allowed", details={"field": "LogConfig"})
    config = value.get("Config") or {}
    if not isinstance(config, dict) or set(config) - {"max-size", "max-file", "compress"}:
        raise _refuse("unsafe_hostconfig", "Log options are limited to rotation", details={"field": "LogConfig"})
    return {"Type": value.get("Type") or "json-file", "Config": config}


def _user_labels(labels):
    if labels in (None, {}):
        return {}
    if not isinstance(labels, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in labels.items()):
        raise _refuse("invalid_request", "Labels must be a string map")
    if any(key.startswith("progon.") for key in labels):
        raise _refuse("reserved_label", "Labels in the progon. namespace are reserved")
    return dict(labels)


def _network_mode(session, mode):
    """(daemon NetworkMode, network object or None)."""
    if mode in ("default", "bridge", ""):
        network = session.default_network()
        return network["Name"], network
    if mode == "none":
        return "none", None
    if mode.startswith("container:"):
        return "container:" + session.owned_container(mode[len("container:"):])["Id"], None
    if mode == "host":
        raise _refuse("unsafe_network", "Host networking is forbidden", EXIT_OWNERSHIP)
    network = session.owned_network(mode)
    return network["Name"], network


def _check_endpoint(endpoint):
    if not isinstance(endpoint, dict) or set(endpoint) - ENDPOINT_KEYS:
        raise _refuse("unsafe_network", "Unknown endpoint fields")
    if any(not _empty(endpoint.get(key)) for key in ENDPOINT_MUST_BE_EMPTY):
        raise _refuse("unsafe_network", "Static addresses, links and driver options are forbidden")
    aliases = endpoint.get("Aliases") or []
    if not isinstance(aliases, list) or any(not isinstance(a, str) or not _VALID_NAME.fullmatch(a) for a in aliases):
        raise _refuse("unsafe_network", "Endpoint aliases must be plain names")


def _endpoint_in(container, network):
    """The container's endpoint in this network (daemon inspect), else None."""
    networks = (container.get("NetworkSettings") or {}).get("Networks") or {}
    if not isinstance(networks, dict):
        return None
    for name, endpoint in networks.items():
        if not isinstance(endpoint, dict):
            continue
        if name == network.get("Name") or (endpoint.get("NetworkID") and endpoint.get("NetworkID") == network.get("Id")):
            return endpoint
    return None


def _default_bridge(name):
    """Whether the caller names Docker's default bridge (the grant's default network stands in for it)."""
    return name in ("default", "bridge", "")


def _with_alias(aliases, alias):
    """`aliases` with `alias` appended once (None adds nothing)."""
    aliases = list(dict.fromkeys(aliases))
    return aliases + [alias] if alias and alias not in aliases else aliases


def _endpoints(session, body, host, network_mode, container_name):
    """The daemon's EndpointsConfig. `container_name` (the caller's name, None for an unnamed create) becomes an
    alias of every endpoint in a network the caller named, as Docker resolves a container's name in its
    user-defined networks; not in the default bridge (no name resolution there in Docker), and not with
    NetworkMode none or container:<x> (no endpoint of its own)."""
    endpoints = {}
    config = (body.get("NetworkingConfig") or {}).get("EndpointsConfig") or {}
    if not isinstance(config, dict):
        raise _refuse("unsafe_network", "EndpointsConfig must be an object")
    mode = host.get("NetworkMode") or "default"
    if network_mode == "none" or network_mode.startswith("container:"):
        container_name = None
    for name, endpoint in config.items():
        _check_endpoint(endpoint or {})
        if _default_bridge(name) and _default_bridge(mode):
            actual = network_mode
        else:
            actual = session.owned_network(name)["Name"]
        entry = endpoints.setdefault(actual, {"Aliases": []})
        entry["Aliases"] = _with_alias(entry["Aliases"] + ((endpoint or {}).get("Aliases") or []),
                                       None if _default_bridge(name) else container_name)
    if container_name and not _default_bridge(mode):
        entry = endpoints.setdefault(network_mode, {"Aliases": []})
        entry["Aliases"] = _with_alias(entry["Aliases"], container_name)
    return endpoints


def _loopback_ports(session, bindings):
    """Every published port is bound to 127.0.0.1; an explicit host port must be free."""
    if not isinstance(bindings, dict):
        raise _refuse("unsafe_port", "PortBindings must be an object", EXIT_OWNERSHIP)
    ports, seen = {}, set()
    published = None
    for port, items in bindings.items():
        if not isinstance(port, str) or not re.fullmatch(r"\d{1,5}/(tcp|udp)", port):
            raise _refuse("unsafe_port", "Ports must look like 8080/tcp", EXIT_OWNERSHIP)
        proto = port.split("/")[1]
        ports[port] = []
        for binding in items or []:
            if not isinstance(binding, dict) or binding.get("HostIp") not in (None, "", "127.0.0.1"):
                raise _refuse("unsafe_port", "Ports are published on 127.0.0.1 only", EXIT_OWNERSHIP)
            host_port = binding.get("HostPort")
            if isinstance(host_port, bool) or host_port in (None, "", "0", 0):
                ports[port].append({"HostIp": "127.0.0.1", "HostPort": ""})
                continue
            if not (isinstance(host_port, int) or (isinstance(host_port, str) and host_port.isdigit())):
                raise _refuse("unsafe_port", "Host port must be 1..65535", EXIT_OWNERSHIP)
            number = int(host_port)
            if not 1 <= number <= 65535:
                raise _refuse("unsafe_port", "Host port must be 1..65535", EXIT_OWNERSHIP)
            if published is None:
                published = _published_ports(session)
            if (proto, number) in seen or (proto, number) in published or session.broker.port_listening(number, proto):
                raise _refuse("port_in_use", "Host port is already in use", EXIT_CAPACITY)
            seen.add((proto, number))
            ports[port].append({"HostIp": "127.0.0.1", "HostPort": str(number)})
    return ports


def _published_ports(session):
    used = set()
    for item in session.docker.json("GET", "/containers/json?all=1"):
        for entry in item.get("Ports") or []:
            if entry.get("PublicPort"):
                used.add((entry.get("Type"), entry["PublicPort"]))
    return used


def _bind_mount(session, source, target, read_only):
    """The daemon's mount for a bind: the grant's socket as a bind, or an existing path under workdir/repo or
    results as a subpath of a bind volume of repo/ or results/ itself (`_Session.bind_volume`), which the run
    container pins (`_Session.check_bind_roots_pinned`). The path is checked here for a clear refusal;
    the daemon resolves it again at every start and refuses a result outside the volume's directory. NoCopy: the
    daemon would otherwise fill an empty directory with the image's files at the target, as for a volume."""
    if not isinstance(source, str) or not source.startswith("/") or "\x00" in source:
        raise _refuse("unsafe_mount", "Bind sources must be absolute paths", EXIT_OWNERSHIP)
    if source in DOCKER_SOCKET_PATHS:
        return {"Type": "bind", "Source": str(socket_path(session.root, session.grant.gid)), "Target": target,
                "ReadOnly": read_only, "BindOptions": {"Propagation": "rprivate"}}
    host_workdir = workdir(session.root, session.grant.gid)
    path = posixpath.normpath(source)
    relative = None
    for base in (CONTAINER_WORKDIR, str(host_workdir)):
        if path == base or path.startswith(base + "/"):
            relative = path[len(base):].lstrip("/")
            break
    parts = relative.split("/") if relative else []
    if not parts or parts[0] not in BINDABLE_SUBDIRS:
        raise _refuse("unsafe_mount", "Bind sources must be inside the workdir's repo/ or results/", EXIT_OWNERSHIP,
                      details={"allowed": [f"{CONTAINER_WORKDIR}/{name}" for name in BINDABLE_SUBDIRS]})
    current = host_workdir
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            raise _refuse("unsafe_mount", "Bind source does not exist", EXIT_OWNERSHIP) from None
        if stat.S_ISLNK(info.st_mode):
            raise _refuse("unsafe_mount", "Bind sources may not pass through symlinks", EXIT_OWNERSHIP)
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise _refuse("unsafe_mount", "Bind source parent is not a directory", EXIT_OWNERSHIP)
        if stat.S_ISSOCK(info.st_mode):
            raise _refuse("unsafe_mount", "Sockets cannot be mounted", EXIT_OWNERSHIP)
    session.check_bind_roots_pinned()
    directory, subpath = parts[0], "/".join(parts[1:])
    options = {"NoCopy": True}
    if subpath:
        session.check_subpath_support()
        options["Subpath"] = subpath
    return {"Type": "volume", "Source": session.bind_volume(directory), "Target": target, "ReadOnly": read_only,
            "VolumeOptions": options}


def _mounts(session, host, body, image_config, container_name, root_user):
    requested = []
    for raw in host.get("Binds") or []:
        if not isinstance(raw, str):
            raise _refuse("invalid_mount", "Binds must be strings")
        pieces = raw.split(":")
        if len(pieces) not in (2, 3):
            raise _refuse("invalid_mount", "Binds must be SOURCE:TARGET[:OPTIONS]")
        options = pieces[2].split(",") if len(pieces) == 3 else []
        if set(options) - {"ro", "rw", "z", "Z"}:
            raise _refuse("invalid_mount", "Bind options are limited to ro, rw, z, Z")
        source, target = pieces[0], pieces[1]
        requested.append({"Type": "bind" if source.startswith("/") else "volume", "Source": source,
                          "Target": target, "ReadOnly": "ro" in options})
    for mount in host.get("Mounts") or []:
        if not isinstance(mount, dict):
            raise _refuse("invalid_mount", "Mounts must be objects")
        requested.append(mount)
    mounts, targets = [], set()
    for mount in requested:
        if set(mount) - {"Type", "Source", "Target", "ReadOnly", "Consistency", "BindOptions", "VolumeOptions"}:
            raise _refuse("invalid_mount", "Unsupported mount property")
        target, source, kind = mount.get("Target"), mount.get("Source") or "", mount.get("Type")
        if not isinstance(target, str) or not target.startswith("/") or ".." in target.split("/"):
            raise _refuse("invalid_mount", "Mount targets must be absolute")
        targets.add(_clean_target(target))
        read_only = bool(mount.get("ReadOnly"))
        if kind == "bind":
            mounts.append(_bind_mount(session, source, target, read_only))
        elif kind == "volume":
            volume_options = mount.get("VolumeOptions") or {}
            if not isinstance(volume_options, dict) or not _empty(volume_options.get("DriverConfig")):
                raise _refuse("unsafe_volume", "Volume driver options are forbidden")
            mounts.append({"Type": "volume", "Source": _owned_volume_name(session, source), "Target": target,
                           "ReadOnly": read_only})
        else:
            raise _refuse("invalid_mount", "Only bind and volume mounts are supported")
    # Anonymous image volumes become owned volumes, so cleanup by label finds them.
    for target in list(body.get("Volumes") or {}) + list(image_config.get("Volumes") or {}):
        if _clean_target(target) not in targets:
            targets.add(_clean_target(target))
            mounts.append({"Type": "volume", "Source": _owned_volume_name(session, ""), "Target": target,
                           "ReadOnly": False})
    return mounts


def _owned_volume_name(session, source):
    if not source:
        return session.create_volume("anon-" + secrets.token_hex(10))["Name"]
    try:
        return session.lookup("volumes", source)["Name"]
    except BrokerError as error:
        if error.code != "not_found":
            raise
    return session.create_volume(source)["Name"]


def validated_ipam(body, host_routes):
    """Bridge networks only; an explicit subnet is one /24 in 10.211/16 or 10.212/16, off every host route."""
    if (body.get("Driver") not in (None, "", "bridge")
            or any(not _empty(body.get(key)) for key in ("Options", "ConfigOnly", "Ingress", "EnableIPv6", "Attachable"))
            or body.get("Internal") not in (None, True, False)
            or body.get("Scope") not in (None, "", "local") or body.get("EnableIPv4") is False
            or any(not _empty(value) for value in (body.get("ConfigFrom") or {}).values())):
        raise _refuse("unsafe_network", "Only a plain IPv4 bridge network is supported")
    ipam = body.get("IPAM") or {}
    if (not isinstance(ipam, dict) or set(ipam) - {"Driver", "Options", "Config"}
            or ipam.get("Driver") not in (None, "", "default") or not _empty(ipam.get("Options"))):
        raise _refuse("unsafe_network", "Custom IPAM drivers and options are forbidden")
    config = ipam.get("Config") or []
    if not config:
        return None
    if (not isinstance(config, list) or len(config) != 1 or not isinstance(config[0], dict)
            or set(config[0]) - {"Subnet", "Gateway", "AuxiliaryAddresses", "IPRange"}
            or not _empty(config[0].get("IPRange"))):
        raise _refuse("unsafe_network", "Use one approved /24 subnet without IPRange")
    item = config[0]
    try:
        subnet = ipaddress.ip_network(item.get("Subnet", ""), strict=True)
        if subnet.version != 4 or subnet.prefixlen != 24 or not any(subnet.subnet_of(pool) for pool in NETWORK_POOLS):
            raise ValueError("pool")
        auxiliary = item.get("AuxiliaryAddresses") or {}
        if not isinstance(auxiliary, dict) or len(auxiliary) > 16:
            raise ValueError("aux")
        values = list(auxiliary.values()) + ([item["Gateway"]] if item.get("Gateway") else [])
        addresses = [ipaddress.ip_address(value) for value in values]
        if len(set(addresses)) != len(addresses) or any(
                a not in subnet or a in (subnet.network_address, subnet.broadcast_address) for a in addresses):
            raise ValueError("address")
    except (ValueError, TypeError):
        raise _refuse("unsafe_network", "Subnet must be 10.211.N.0/24 or 10.212.N.0/24 with addresses inside it") from None
    if any(subnet.overlaps(route) for route in host_routes()):
        raise _refuse("network_host_route_overlap", "Subnet overlaps a host route", EXIT_CAPACITY)
    out = {"Subnet": str(subnet)}
    if item.get("Gateway"):
        out["Gateway"] = str(ipaddress.ip_address(item["Gateway"]))
    if auxiliary:
        out["AuxiliaryAddresses"] = {k: str(ipaddress.ip_address(v)) for k, v in auxiliary.items()}
    return {"Driver": "default", "Config": [out]}


def _check_registry_auth(headers, names):
    """Registry credentials are the host's; a caller may send only empty auth objects."""
    for name in names:
        value = headers.get(name)
        if not value:
            continue
        try:
            if len(value) > 8192:
                raise ValueError("size")
            decoded = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        except (ValueError, TypeError):
            raise _refuse("registry_auth_refused", "Registry credentials are provider-managed", EXIT_OWNERSHIP) from None

        def empty(item):
            if isinstance(item, dict):
                return all(empty(v) for k, v in item.items() if k != "serveraddress")
            return item in ("", None)

        if not empty(decoded):
            raise _refuse("registry_auth_refused", "Registry credentials are provider-managed", EXIT_OWNERSHIP)


class _BytesReader:
    def __init__(self, data):
        self.data, self.offset = data, 0

    def read(self, size):
        chunk = self.data[self.offset:self.offset + size]
        self.offset += len(chunk)
        return chunk


QUIET_OUTPUT = 1024 * 1024  # bytes of a quiet build's output kept for the case that it fails: its end


class _Tail:
    """The last chunks given to `add`, at most `limit` bytes of them in all (a chunk is one JSON line, kept whole)."""

    def __init__(self, limit):
        self.chunks, self._limit, self._size = collections.deque(), limit, 0

    def add(self, chunk):
        self.chunks.append(chunk)
        self._size += len(chunk)
        while self._size > self._limit:
            self._size -= len(self.chunks.popleft())


def _json_line(value):
    return (json.dumps(value) + "\n").encode()
