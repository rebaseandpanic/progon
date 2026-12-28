"""Site configuration: `<root>/server.toml` (protocol §2) and the location of the root."""

import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .errors import ProgonError

CONFIG_NAME = "server.toml"

# Defaults of the format, documented in the protocol (§2). Every other key is required.
DEFAULTS = {
    "activation_seconds": 900,
    "lease_grace_seconds": 600,
    "retention_days": 7,
    # how often a floating image tag is checked with its registry (protocol §5); 0: on every `image`
    "image_check_seconds": 3600,
    # the share of its granted CPU a live grant past its startup window keeps in admission's room (protocol §4)
    "cpu_floor": 0.5,
    # how many whole months the run history keeps a month after its last moment (protocol §2, `state/history/`)
    "history_months": 6,
    # seconds gc keeps a project image folder's content in the image store after its last use (protocol §2)
    "context_keep_seconds": 7 * 24 * 3600,
    # seconds gc keeps an image of the root's build cache after its last use (protocol §2 "Build cache")
    "build_cache_keep_seconds": 7 * 24 * 3600,
    "image_gc_keep_seconds": 7 * 24 * 3600,
    "image_gc_min_free_mib": 15 * 1024,
    "image_gc_budget_seconds": 5,
    "image_gc_mode": "enforce",
    # the source store (protocol §2 "Source store"): whether this root uses it, the most bytes a client may send of
    # the contents the store lacks before it sends the archive instead, how long gc keeps a content after its last use,
    # and the bytes gc keeps the store below (0: no cap)
    "source_store_enabled": False,
    "source_fallback_bytes": 32 * 1024 * 1024,
    "source_keep_seconds": 24 * 3600,
    "source_store_max_bytes": 20 * 1024 ** 3,
}


@dataclass(frozen=True)
class Reserve:
    cpu: float
    memory_mib: int
    disk_mib: int


@dataclass(frozen=True)
class Config:
    reserve: Reserve
    activation_seconds: int
    lease_grace_seconds: int
    retention_days: int
    reclaim_image: str
    runner_uid: int
    runner_gid: int
    logs_max_bytes: int
    image_check_seconds: int = 3600
    cpu_floor: float = 0.5
    history_months: int = 6
    # Optional: the image of the per-grant BuildKit daemon (protocol §6). Absent: runner specs with `buildkit` are refused.
    buildkit_image: str | None = None
    # Optional: grant networks with IPv6 (a ULA subnet of the daemon's, NAT66 egress) on a host with an IPv6 default
    # route (protocol §2)
    run_network_ipv6: bool = False
    # Optional: the image store directory, shared by every root on the Docker daemon (protocol §2); absent: the
    # default below the server user's home (imagestore.configured_path)
    image_store: str | None = None
    docker_image_dir: str | None = None
    context_keep_seconds: int = 7 * 24 * 3600
    build_cache_keep_seconds: int = 7 * 24 * 3600
    image_gc_keep_seconds: int = 7 * 24 * 3600
    image_gc_min_free_mib: int = 15 * 1024
    image_gc_budget_seconds: int = 5
    image_gc_mode: str = "enforce"
    source_store_enabled: bool = False
    # Optional: the source store directory, shared by every root of the server's user (protocol §2); absent: the
    # default below the server user's home (sourcestore.configured_path)
    source_store: str | None = None
    source_fallback_bytes: int = 32 * 1024 * 1024
    source_keep_seconds: int = 24 * 3600
    source_store_max_bytes: int = 20 * 1024 ** 3
    # The whole parsed document: other components (broker, gateway) read their own keys.
    raw: dict = field(default_factory=dict, compare=False)


def default_root():
    """Parent of the directory holding the running entry (`<root>/bin/progon-server.pyz`).

    Inside a zipapp `__file__` lies below the pyz file; from a checkout the entry is
    the package directory itself.
    """
    package_dir = Path(__file__).resolve().parent
    entry = package_dir
    for candidate in package_dir.parents:
        if candidate.is_file():
            entry = candidate
            break
    return entry.parent.parent


def load(root):
    path = Path(root) / CONFIG_NAME
    try:
        with open(path, "rb") as handle:
            document = tomllib.load(handle)
    except FileNotFoundError:
        raise ProgonError("config_invalid", "server configuration is missing", {"path": str(path)})
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ProgonError("config_invalid", "server configuration cannot be read: %s" % exc, {"path": str(path)})
    return parse(document, path)


def parse(document, path="server.toml"):
    reserve_table = document.get("reserve")
    if not isinstance(reserve_table, dict):
        raise _invalid(path, "reserve", "table [reserve] is required")
    reserve = Reserve(
        cpu=_number(reserve_table, "cpu", path, "reserve.", minimum=0),
        memory_mib=_integer(reserve_table, "memory_mib", path, "reserve.", minimum=0),
        disk_mib=_integer(reserve_table, "disk_mib", path, "reserve.", minimum=0),
    )
    image_gc_mode = _value(document, "image_gc_mode", path, "")
    if image_gc_mode not in ("enforce", "dry-run"):
        raise _invalid(path, "image_gc_mode", "must be enforce or dry-run")
    return Config(
        reserve=reserve,
        activation_seconds=_integer(document, "activation_seconds", path, minimum=1),
        lease_grace_seconds=_integer(document, "lease_grace_seconds", path, minimum=0),
        retention_days=_integer(document, "retention_days", path, minimum=0),
        reclaim_image=_string(document, "reclaim_image", path),
        runner_uid=_integer(document, "runner_uid", path, minimum=0),
        runner_gid=_integer(document, "runner_gid", path, minimum=0),
        logs_max_bytes=_integer(document, "logs_max_bytes", path, minimum=4096),
        image_check_seconds=_integer(document, "image_check_seconds", path, minimum=0),
        cpu_floor=_number(document, "cpu_floor", path, minimum=0, maximum=1),
        history_months=_integer(document, "history_months", path, minimum=1),
        buildkit_image=_string(document, "buildkit_image", path) if "buildkit_image" in document else None,
        run_network_ipv6=_boolean(document, "run_network_ipv6", path) if "run_network_ipv6" in document else False,
        image_store=_absolute_path(document, "image_store", path) if "image_store" in document else None,
        docker_image_dir=_absolute_path(document, "docker_image_dir", path) if "docker_image_dir" in document else None,
        context_keep_seconds=_integer(document, "context_keep_seconds", path, minimum=0),
        build_cache_keep_seconds=_integer(document, "build_cache_keep_seconds", path, minimum=0),
        image_gc_keep_seconds=_integer(document, "image_gc_keep_seconds", path, minimum=0),
        image_gc_min_free_mib=_integer(document, "image_gc_min_free_mib", path, minimum=0),
        image_gc_budget_seconds=_integer(document, "image_gc_budget_seconds", path, minimum=0),
        image_gc_mode=image_gc_mode,
        source_store_enabled=_boolean(document, "source_store_enabled", path),
        source_store=_absolute_path(document, "source_store", path) if "source_store" in document else None,
        source_fallback_bytes=_integer(document, "source_fallback_bytes", path, minimum=0),
        source_keep_seconds=_integer(document, "source_keep_seconds", path, minimum=0),
        source_store_max_bytes=_integer(document, "source_store_max_bytes", path, minimum=0),
        raw=document,
    )


def _value(table, key, path, prefix):
    if key in table:
        return table[key]
    if not prefix and key in DEFAULTS:
        return DEFAULTS[key]
    raise _invalid(path, prefix + key, "key is required")


def _integer(table, key, path, prefix="", minimum=None):
    value = _value(table, key, path, prefix)
    if isinstance(value, bool) or not isinstance(value, int) or (minimum is not None and value < minimum):
        raise _invalid(path, prefix + key, "must be an integer >= %s" % minimum)
    return value


def _number(table, key, path, prefix="", minimum=None, maximum=None):
    value = _value(table, key, path, prefix)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        bound = "a number >= %s" % minimum if maximum is None else "a number from %s to %s" % (minimum, maximum)
        raise _invalid(path, prefix + key, "must be " + bound)
    return float(value)


def _boolean(table, key, path, prefix=""):
    value = _value(table, key, path, prefix)
    if not isinstance(value, bool):
        raise _invalid(path, prefix + key, "must be true or false")
    return value


def _string(table, key, path, prefix=""):
    value = _value(table, key, path, prefix)
    if not isinstance(value, str) or not value.strip():
        raise _invalid(path, prefix + key, "must be a non-empty string")
    return value


def _absolute_path(table, key, path):
    value = _string(table, key, path)
    if not value.startswith("/"):
        raise _invalid(path, key, "must be an absolute path")
    return value


def _invalid(path, key, reason):
    return ProgonError("config_invalid", "server configuration: %s: %s" % (key, reason),
                       {"path": str(path), "key": key})
