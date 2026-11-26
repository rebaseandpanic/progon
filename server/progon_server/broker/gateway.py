"""Symbolic host gateway for broker-created containers.

`ExtraHosts: ["NAME:host-gateway"]` is rewritten to `NAME:<gateway IP of the grant bridge the
container joins>`. The relay (relay.py) listens on that gateway IP at every port the grant
publishes, so `NAME:<mapped port>` reaches a sibling service without exposing the VM's own
host gateway or any port outside the grant. Literal addresses are refused.
"""

import ipaddress
import re

from progon_server.broker.errors import EXIT_INFRASTRUCTURE, EXIT_OWNERSHIP, EXIT_STATE, EXIT_USAGE, BrokerError

MAX_NAMES = 16
_ENTRY = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?):host-gateway")


def network_gateway(network):
    """The IPv4 gateway of a bridge network object from the daemon."""
    for config in ((network or {}).get("IPAM") or {}).get("Config") or []:
        value = (config or {}).get("Gateway")
        try:
            if value and ipaddress.ip_address(value).version == 4:
                return value
        except ValueError:
            continue
    raise BrokerError("gateway_unavailable", "The network has no IPv4 gateway", EXIT_INFRASTRUCTURE)


def extra_hosts(values, enabled, network):
    """Rewrite NAME:host-gateway entries; `network` is the bridge the container joins (None for none/container:)."""
    if values in (None, []):
        return []
    if not isinstance(values, list) or len(values) > MAX_NAMES:
        raise BrokerError("invalid_extra_hosts", f"Use at most {MAX_NAMES} NAME:host-gateway entries", EXIT_USAGE)
    names = []
    for value in values:
        match = _ENTRY.fullmatch(value) if isinstance(value, str) else None
        if not match:
            raise BrokerError("literal_extra_hosts_refused", "Only NAME:host-gateway entries are supported",
                              EXIT_OWNERSHIP)
        name = match.group(1)
        if name.lower() in {n.lower() for n in names} or name.lower() in ("localhost", "localhost.localdomain"):
            raise BrokerError("invalid_extra_hosts", "Gateway names must be unique and not localhost", EXIT_USAGE)
        names.append(name)
    if not enabled:
        raise BrokerError("gateway_not_enabled", "host-gateway needs the grant's gateway (runner spec gateway: true)",
                          EXIT_STATE)
    if network is None:
        raise BrokerError("gateway_network_unsupported", "host-gateway needs a bridge network", EXIT_STATE)
    address = network_gateway(network)
    return [f"{name}:{address}" for name in names]
