"""Thin wrapper over openstacksdk 4.x: the only module that talks to Neutron/Keystone.

Everything returned is a plain dataclass, so the engines never touch SDK objects and
unit tests can substitute ``tests/fake_cloud.FakeCloud`` (same public methods).
SDK exceptions (``openstack.exceptions.*``) propagate unchanged.

Note: ``conn.network.add_dhcp_agent_to_network`` / ``remove_dhcp_agent_from_network``
(sdk network/v2/agent.py add_agent_to_network/remove_agent_from_network) call
``session.post/delete`` without raising on HTTP errors (Proxy.request raise_exc=False),
so a 409/404 would be silently ignored. This wrapper issues the same POST/DELETE
itself and runs ``exceptions.raise_from_response``.
"""

from __future__ import annotations

import functools
import time
from dataclasses import dataclass, field
from typing import Any

import requests
from keystoneauth1 import exceptions as ks_exceptions
from openstack import exceptions

DHCP_AGENT_TYPE = "DHCP agent"
OVN_CONTROLLER_AGENT_TYPE = "OVN Controller agent"
# neutron common/ovn/constants.py:94-97
OVN_CONTROLLER_AGENT_TYPES = ("OVN Controller agent", "OVN Controller Gateway agent")
OVN_METADATA_AGENT_TYPES = ("OVN Metadata agent", "OVN Neutron agent")
RESERVED_DHCP_PORT = "reserved_dhcp_port"
READ_RETRIES = 3  # extra attempts for GET/list calls on 5xx or connection errors; writes are never retried


def transient(exc: BaseException) -> bool:
    if isinstance(exc, exceptions.HttpException):
        code = getattr(exc, "status_code", None)
        return isinstance(code, int) and code >= 500
    return isinstance(exc, (ks_exceptions.ConnectionError, requests.ConnectionError, requests.Timeout))


def read_retry(fn):
    """Retry an idempotent read up to READ_RETRIES times (backoff 1, 2, 4 s) on transient errors."""

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        for attempt in range(READ_RETRIES + 1):
            try:
                return fn(self, *args, **kwargs)
            except Exception as exc:  # noqa: BLE001 - filtered by transient()
                if attempt >= READ_RETRIES or not transient(exc):
                    raise
                self._sleep(2 ** attempt)
        raise AssertionError("unreachable")  # pragma: no cover

    return wrapper


# --------------------------------------------------------------------- models
@dataclass
class Agent:
    id: str
    host: str
    agent_type: str = DHCP_AGENT_TYPE
    alive: bool = True
    admin_state_up: bool = True
    heartbeat_at: str | None = None


@dataclass
class Port:
    id: str
    network_id: str
    name: str = ""
    device_owner: str = ""
    device_id: str = ""
    binding_host_id: str | None = None
    status: str = "DOWN"
    fixed_ips: list = field(default_factory=list)
    allowed_address_pairs: list = field(default_factory=list)
    revision_number: int | None = None
    project_id: str | None = None


@dataclass
class Subnet:
    id: str
    network_id: str
    cidr: str
    name: str = ""
    ip_version: int = 4
    gateway_ip: str | None = None
    enable_dhcp: bool = True
    allocation_pools: list = field(default_factory=list)
    dns_nameservers: list = field(default_factory=list)
    host_routes: list = field(default_factory=list)
    service_types: list = field(default_factory=list)
    description: str = ""
    segment_id: str | None = None
    subnetpool_id: str | None = None
    ipv6_address_mode: str | None = None
    ipv6_ra_mode: str | None = None
    tags: list = field(default_factory=list)
    project_id: str | None = None


@dataclass
class Network:
    id: str
    name: str = ""
    project_id: str | None = None
    admin_state_up: bool = True
    network_type: str | None = None
    physical_network: str | None = None
    segmentation_id: int | None = None
    segments: list | None = None
    shared: bool = False
    router_external: bool = False
    mtu: int | None = None
    port_security_enabled: bool | None = None
    description: str = ""
    tags: list = field(default_factory=list)
    vlan_transparent: bool | None = None
    dns_domain: str | None = None
    qos_policy_id: str | None = None
    created_at: str | None = None
    subnet_ids: list = field(default_factory=list)


@dataclass
class Project:
    id: str
    name: str
    domain_id: str | None = None


# --------------------------------------------------------------------- converters
def _agent(a) -> Agent:
    return Agent(id=a.id, host=a.host or "", agent_type=a.agent_type or "",
                 alive=bool(a.is_alive), admin_state_up=bool(a.is_admin_state_up),
                 heartbeat_at=a.last_heartbeat_at)


def _port(p) -> Port:
    return Port(id=p.id, network_id=p.network_id, name=p.name or "", device_owner=p.device_owner or "",
                device_id=p.device_id or "", binding_host_id=p.binding_host_id, status=p.status or "",
                fixed_ips=[{"subnet_id": f.get("subnet_id"), "ip_address": f.get("ip_address")}
                           for f in (p.fixed_ips or [])],
                allowed_address_pairs=[dict(x) for x in (p.allowed_address_pairs or [])],
                revision_number=p.revision_number, project_id=p.project_id)


def _subnet(s) -> Subnet:
    return Subnet(id=s.id, network_id=s.network_id, cidr=s.cidr, name=s.name or "",
                  ip_version=int(s.ip_version or 4), gateway_ip=s.gateway_ip,
                  enable_dhcp=bool(s.is_dhcp_enabled), allocation_pools=list(s.allocation_pools or []),
                  dns_nameservers=list(s.dns_nameservers or []), host_routes=list(s.host_routes or []),
                  service_types=list(s.service_types or []), description=s.description or "",
                  segment_id=s.segment_id, subnetpool_id=s.subnet_pool_id,
                  ipv6_address_mode=s.ipv6_address_mode, ipv6_ra_mode=s.ipv6_ra_mode,
                  tags=list(s.tags or []), project_id=s.project_id)


def _int_or_none(v):
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _network(n) -> Network:
    return Network(id=n.id, name=n.name or "", project_id=n.project_id,
                   admin_state_up=bool(n.is_admin_state_up) if n.is_admin_state_up is not None else True,
                   network_type=n.provider_network_type, physical_network=n.provider_physical_network,
                   segmentation_id=_int_or_none(n.provider_segmentation_id), segments=n.segments,
                   shared=bool(n.is_shared), router_external=bool(n.is_router_external), mtu=n.mtu,
                   port_security_enabled=n.is_port_security_enabled, description=n.description or "",
                   tags=list(n.tags or []), vlan_transparent=n.is_vlan_transparent, dns_domain=n.dns_domain,
                   qos_policy_id=n.qos_policy_id, created_at=n.created_at, subnet_ids=list(n.subnet_ids or []))


def _project(p) -> Project:
    return Project(id=p.id, name=p.name or "", domain_id=p.domain_id)


# --------------------------------------------------------------------- wrapper
class NeutronOps:
    """All SDK calls used by the tool (DESIGN-V2 §1.4, DESIGN-NETSYNC §1.2)."""

    def __init__(self, conn: Any, sleep=time.sleep):
        self.conn = conn
        self._ext: set[str] | None = None
        self._sleep = sleep

    # identity / auth
    def check_auth(self) -> None:
        self.conn.authorize()

    @read_retry
    def current_project_id(self) -> str | None:
        return self.conn.current_project_id

    @read_retry
    def find_project(self, name_or_id: str, domain_id: str | None = None) -> Project | None:
        query = {"domain_id": domain_id} if domain_id else {}
        p = self.conn.identity.find_project(name_or_id, ignore_missing=True, **query)
        return _project(p) if p else None

    @read_retry
    def projects(self) -> list[Project]:
        return [_project(p) for p in self.conn.identity.projects()]

    @read_retry
    def find_domain(self, name_or_id: str) -> tuple[str, str] | None:
        d = self.conn.identity.find_domain(name_or_id, ignore_missing=True)
        return (d.id, d.name) if d else None

    @read_retry
    def get_domain_name(self, domain_id: str) -> str | None:
        try:
            return self.conn.identity.get_domain(domain_id).name
        except exceptions.NotFoundException:
            return None

    # agents
    @read_retry
    def agents(self, agent_type: str | None = None) -> list[Agent]:
        query = {"agent_type": agent_type} if agent_type else {}
        return [_agent(a) for a in self.conn.network.agents(**query)]

    @read_retry
    def hosting_agents(self, network_id: str) -> list[Agent]:
        return [_agent(a) for a in self.conn.network.network_hosting_dhcp_agents(network_id)]

    def remove_agent(self, agent_id: str, network_id: str) -> None:
        resp = self.conn.network.delete(f"/agents/{agent_id}/dhcp-networks/{network_id}")
        exceptions.raise_from_response(resp)

    def add_agent(self, agent_id: str, network_id: str) -> None:
        resp = self.conn.network.post(f"/agents/{agent_id}/dhcp-networks", json={"network_id": network_id})
        exceptions.raise_from_response(resp)

    # networks
    @read_retry
    def networks(self, **filters: Any) -> list[Network]:
        return [_network(n) for n in self.conn.network.networks(**filters)]

    @read_retry
    def get_network(self, network_id: str) -> Network | None:
        try:
            return _network(self.conn.network.get_network(network_id))
        except exceptions.NotFoundException:
            return None

    def create_network(self, attrs: dict) -> Network:
        return _network(self.conn.network.create_network(**attrs))

    def delete_network(self, network_id: str) -> None:
        self.conn.network.delete_network(network_id, ignore_missing=False)

    # subnets
    @read_retry
    def subnets_of(self, network_id: str) -> list[Subnet]:
        return [_subnet(s) for s in self.conn.network.subnets(network_id=network_id)]

    @read_retry
    def subnets(self, **filters: Any) -> list[Subnet]:
        return [_subnet(s) for s in self.conn.network.subnets(**filters)]

    @read_retry
    def get_subnet(self, subnet_id: str) -> Subnet | None:
        try:
            return _subnet(self.conn.network.get_subnet(subnet_id))
        except exceptions.NotFoundException:
            return None

    def create_subnet(self, attrs: dict) -> Subnet:
        return _subnet(self.conn.network.create_subnet(**attrs))

    def update_subnet_pools(self, subnet_id: str, pools: list) -> Subnet:
        return _subnet(self.conn.network.update_subnet(subnet_id, allocation_pools=pools))

    def delete_subnet(self, subnet_id: str) -> None:
        self.conn.network.delete_subnet(subnet_id, ignore_missing=False)

    # ports
    @read_retry
    def ports_of(self, network_id: str, device_owner: str | None = None,
                 device_id: str | None = None) -> list[Port]:
        query: dict[str, Any] = {"network_id": network_id}
        if device_owner:
            query["device_owner"] = device_owner
        if device_id:
            query["device_id"] = device_id
        return [_port(p) for p in self.conn.network.ports(**query)]

    @read_retry
    def get_port(self, port_id: str) -> Port | None:
        try:
            return _port(self.conn.network.get_port(port_id))
        except exceptions.NotFoundException:
            return None

    def update_fixed_ips(self, port_id: str, fixed_ips: list, revision: int | None) -> Port:
        """PUT with If-Match: revision_number=N (compare-and-swap)."""
        return _port(self.conn.network.update_port(port_id, if_revision=revision, fixed_ips=fixed_ips))

    # tags / extensions / quota
    def set_tags(self, kind: str, resource_id: str, tags: list[str]) -> None:
        if kind == "network":
            res = self.conn.network.get_network(resource_id)
        elif kind == "subnet":
            res = self.conn.network.get_subnet(resource_id)
        else:
            raise ValueError(kind)
        self.conn.network.set_tags(res, tags)

    @read_retry
    def extension_aliases(self) -> set[str]:
        if self._ext is None:
            self._ext = {e.alias for e in self.conn.network.extensions()}
        return self._ext

    @read_retry
    def quota_details(self, project_id: str) -> dict[str, dict]:
        q = self.conn.network.get_quota(project_id, details=True)
        return {"network": dict(q.networks or {}), "subnet": dict(q.subnets or {}), "port": dict(q.ports or {})}

    def update_quota(self, project_id: str, limits: dict[str, int]) -> None:
        attrs = {f"{resource}s": value for resource, value in limits.items()}
        self.conn.network.update_quota(project_id, **attrs)
