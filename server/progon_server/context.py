"""Everything a command needs: root, configuration and the outside world.

The outside world (Docker, the clock, the host sampler, the broker and image
preparation components) is held here so that tests can replace it.
"""

import importlib
import os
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
    capacity_sampler: Callable[..., "admission.HostCapacity"] = admission.sample_capacity
    broker: Any = field(default_factory=lambda: LazyModule("progon_server.broker"))
    preparation: Any = field(default_factory=lambda: LazyModule("progon_server.preparation"))
    spawn_gc: Any = None  # starts the detached gc pass of `acquire`; None: release.spawn_gc
    ipv6_route: Callable[[], bool] = admission.ipv6_default_route  # whether the host has an IPv6 default route
    monotonic: Callable[[], float] = time.monotonic  # elapsed time within one command, whatever the wall clock does
    sleep: Callable[[float], None] = time.sleep
    statvfs: Callable[..., Any] = os.statvfs  # the room of a filesystem the image stage writes
    loadavg: Callable[[], tuple] = os.getloadavg  # the host's load averages (1, 5, 15 minutes) `status` shows
    device: Callable[[Any], int] = lambda path: os.stat(path).st_dev  # the filesystem of a path (imagedisk)
    # The image stage (imagestage): the registry and daemon of external images, the builder of a folder, the start
    # of its executor (None: imagestage._spawn) and the start ticks of a pid (None: /proc)
    registry: Any = None  # None: imageresolve.Registry()
    image_daemon: Any = None  # None: imageexternal.Daemon()
    image_builder: Any = field(default_factory=lambda: LazyModule("progon_server.imagebuilder"))
    spawn_stage: Any = None
    stage_ticks: Any = None
    # The start ticks of a pid (None: broker.context.process_start_ticks): whether the writer of a source store
    # operation still lives (sourcestore)
    process_ticks: Any = None

    def now(self):
        return self.clock()
