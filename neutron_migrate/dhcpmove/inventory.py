"""Per-network inventory: subnets, ports (queried per network, M5), hosting agents."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from neutron_migrate.neutron_ops import RESERVED_DHCP_PORT, Agent, Network, Port, Subnet

DHCP_OWNER = "network:dhcp"
ROUTER_INTERFACE_OWNERS = (
    "network:router_interface",
    "network:ha_router_replicated_interface",
    "network:router_interface_distributed",
)


def expected_device_id(host: str, network_id: str) -> str:
    """dhcp<uuid5(NAMESPACE_DNS, short hostname)>-<network_id> (neutron common/utils.py:132-140)."""
    short = (host or "").split(".")[0]
    return f"dhcp{uuid.uuid5(uuid.NAMESPACE_DNS, str(short))}-{network_id}"


@dataclass
class NetInventory:
    network: Network
    subnets: list[Subnet] = field(default_factory=list)
    ports: list[Port] = field(default_factory=list)
    hosting: list[Agent] = field(default_factory=list)

    @property
    def dhcp_ports(self) -> list[Port]:
        return [p for p in self.ports if p.device_owner == DHCP_OWNER and p.device_id != RESERVED_DHCP_PORT]

    @property
    def reserved_ports(self) -> list[Port]:
        return [p for p in self.ports if p.device_id == RESERVED_DHCP_PORT]

    def subnet(self, subnet_id: str) -> Subnet | None:
        return next((s for s in self.subnets if s.id == subnet_id), None)


def collect(ops, network: Network) -> NetInventory:
    return NetInventory(
        network=network,
        subnets=ops.subnets_of(network.id),
        ports=ops.ports_of(network.id),
        hosting=ops.hosting_agents(network.id),
    )


def agent_for_device(agents: list[Agent], device_id: str, network_id: str) -> Agent | None:
    for a in agents:
        if expected_device_id(a.host, network_id) == device_id:
            return a
    return None
