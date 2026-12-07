"""Everything a command needs: root, configuration and the outside world.

The outside world (Docker, the clock, the host sampler, the broker and image
preparation components) is held here so that tests can replace it.
"""

import importlib
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import admission
from .config import Config
from .docker import Docker


class LazyModule:
    """Imports a sibling component on first use (it may be absent in a partial build)."""

    def __init__(self, name):
        self._name = name

    def __getattr__(self, attribute):
        module = importlib.import_module(self._name)
        return getattr(module, attribute)


@dataclass
class Context:
    root: Path
    config: Config
    docker: Any = field(default_factory=Docker)
    clock: Callable[[], float] = time.time
    sampler: Callable[..., "admission.HostSample"] = admission.sample_host
    broker: Any = field(default_factory=lambda: LazyModule("progon_server.broker"))
    preparation: Any = field(default_factory=lambda: LazyModule("progon_server.preparation"))
    spawn_gc: Any = None  # starts the detached gc pass of `acquire`; None: release.spawn_gc
    ipv6_route: Callable[[], bool] = admission.ipv6_default_route  # whether the host has an IPv6 default route
    monotonic: Callable[[], float] = time.monotonic  # elapsed time within one command, whatever the wall clock does

    def now(self):
        return self.clock()
