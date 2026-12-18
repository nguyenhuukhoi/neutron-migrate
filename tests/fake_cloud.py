"""In-memory Neutron/Keystone fake with the same public methods as NeutronOps.

Simulates (DESIGN-V2 §13.1): DHCP agent remove -> port device_id becomes
reserved_dhcp_port (+ DOWN), add -> agent adopts the first reserved port (+ ACTIVE),
409 on duplicate add, If-Match revision check (412), duplicate IP (409), scheduler
re-add / third agent via hooks, OVN metadata port auto-create on network create and
IPAM allocation from the pool on subnet create (IpAddressGenerationFailure when empty).
"""

from __future__ import annotations

import copy
import ipaddress
import uuid

from openstack import exceptions

from neutron_migrate.dhcpmove.inventory import expected_device_id
from neutron_migrate.journal import iso
from neutron_migrate.neutron_ops import (
    DHCP_AGENT_TYPE,
    OVN_CONTROLLER_AGENT_TYPE,
    RESERVED_DHCP_PORT,
    Agent,
    Network,
    Port,
    Project,
    Subnet,
)

AUTO_DELETE_OWNERS = ("network:dhcp", "network:distributed", "network:floatingip_agent_gateway")


def uid() -> str:
    return str(uuid.uuid4())


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.t = start
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


class FakeCloud:
    def __init__(self, clock: FakeClock | None = None, *, ovn: bool = False, project_id: str = "p-admin",
                 extensions: set[str] | None = None, physnet_mtu: int = 1500):
        self.clock = clock or FakeClock()
        self.ovn = ovn
        self.project_id = project_id
        self.networks_: dict[str, Network] = {}
        self.subnets_: dict[str, Subnet] = {}
        self.ports_: dict[str, Port] = {}
        self.agents_: dict[str, Agent] = {}
        self.bindings: dict[str, list[str]] = {}
        self.projects_: dict[str, Project] = {}
        self.domains: dict[str, str] = {"default": "Default"}
        self.quotas: dict[str, dict] = {}
        self.ext = set(extensions) if extensions is not None else {
            "provider", "standard-attr-tag", "tag-creation", "vlan-transparent", "dns-domain-ports"}
        self.physnet_mtu = physnet_mtu
        # kolla 2026.1 lists 'tag-creation' but rejects tags in POST (lab BUG-NS1)
        self.reject_tags_in_post = True
        self.calls: list[tuple] = []
        self.identity_forbidden = False
        self.projects_forbidden = False
        self.admin = True
        self.agents_hidden = False  # member creds: GET /agents is policy-filtered to [] (no 403)
        self.auth_error: Exception | None = None
        self.auto_adopt = True
        self.down_on_remove = True
        self.active_delay_polls = 0  # get_port calls before an adopted port turns ACTIVE
        self._pending_active: dict[str, int] = {}
        self.on_remove: list = []
        self.on_add: list = []
        self.on_update: list = []
        self.on_create_subnet: list = []
        self.fail_update: list[Exception] = []
        self.add_project(project_id, "admin")

    # ================================================================== builders
    def add_project(self, pid: str, name: str, domain_id: str = "default") -> Project:
        p = Project(id=pid, name=name, domain_id=domain_id)
        self.projects_[pid] = p
        return p

    def new_agent(self, host: str, *, alive: bool = True, admin_up: bool = True, agent_type: str = DHCP_AGENT_TYPE,
                  heartbeat_age: float = 5.0, agent_id: str | None = None) -> Agent:
        hb = iso(self.clock.time() - heartbeat_age).replace("T", " ").rstrip("Z")[:19]
        a = Agent(id=agent_id or uid(), host=host, agent_type=agent_type, alive=alive,
                  admin_state_up=admin_up, heartbeat_at=hb)
        self.agents_[a.id] = a
        return a

    def add_network(self, name: str, *, project_id: str | None = None, network_type: str = "vlan",
                    physnet: str | None = "physnet1", segid: int | None = 100, mtu: int = 1500,
                    admin_up: bool = True, net_id: str | None = None, **kw) -> Network:
        n = Network(id=net_id or uid(), name=name, project_id=project_id or self.project_id,
                    admin_state_up=admin_up, network_type=network_type,
                    physical_network=physnet if network_type in ("vlan", "flat") else None,
                    segmentation_id=segid if network_type in ("vlan", "vxlan", "geneve") else None, mtu=mtu,
                    created_at="2026-01-01T00:00:00Z", **kw)
        self.networks_[n.id] = n
        self.bindings.setdefault(n.id, [])
        if self.ovn:
            self._metadata_port(n)
        return n

    def add_subnet(self, network: Network, cidr: str, *, name: str = "", gateway: str | None = "auto",
                   enable_dhcp: bool = True, pools=None, ip_version: int | None = None, subnet_id: str | None = None,
                   **kw) -> Subnet:
        net = ipaddress.ip_network(cidr, strict=False)
        if gateway == "auto":
            gateway = str(net.network_address + 1)
        if pools is None:
            if net.version == 4 and net.prefixlen <= 30:
                pools = [{"start": str(net.network_address + 2), "end": str(net.broadcast_address - 1)}]
            else:
                pools = []
        s = Subnet(id=subnet_id or uid(), network_id=network.id, cidr=str(net), name=name,
                   ip_version=ip_version or net.version, gateway_ip=gateway, enable_dhcp=enable_dhcp,
                   allocation_pools=pools, project_id=network.project_id, **kw)
        self.subnets_[s.id] = s
        self.networks_[network.id].subnet_ids.append(s.id)
        return s

    def add_port(self, network: Network, ips: list[tuple[Subnet, str]] | None = None, *, name: str = "",
                 owner: str = "compute:nova", device_id: str = "", host: str | None = None, status: str = "ACTIVE",
                 aap: list[str] | None = None, port_id: str | None = None) -> Port:
        p = Port(id=port_id or uid(), network_id=network.id, name=name, device_owner=owner,
                 device_id=device_id or uid(), binding_host_id=host, status=status,
                 fixed_ips=[{"subnet_id": s.id, "ip_address": ip} for s, ip in (ips or [])],
                 allowed_address_pairs=[{"ip_address": a, "mac_address": "fa:16:3e:00:00:01"} for a in aap or []],
                 revision_number=1, project_id=network.project_id)
        self.ports_[p.id] = p
        return p

    def add_dhcp_port(self, network: Network, agent: Agent, ips: list[tuple[Subnet, str]], *, name: str = "",
                      port_id: str | None = None) -> Port:
        p = self.add_port(network, ips, name=name, owner="network:dhcp",
                          device_id=expected_device_id(agent.host, network.id), host=agent.host,
                          port_id=port_id)
        if agent.id not in self.bindings.setdefault(network.id, []):
            self.bindings[network.id].append(agent.id)
        return p

    def port(self, pid: str) -> Port:
        return self.ports_[pid]

    def _bump(self, p: Port) -> None:
        p.revision_number = (p.revision_number or 0) + 1

    def _metadata_port(self, n: Network) -> Port:
        p = Port(id=uid(), network_id=n.id, name="", device_owner="network:distributed",
                 device_id=f"ovnmeta-{n.id}", status="DOWN", fixed_ips=[], revision_number=1,
                 project_id=n.project_id)
        self.ports_[p.id] = p
        return p

    # ================================================================== identity
    def check_auth(self) -> None:
        self.calls.append(("check_auth",))
        if self.auth_error:
            raise self.auth_error

    def current_project_id(self) -> str:
        return self.project_id

    def find_project(self, name_or_id: str, domain_id: str | None = None) -> Project | None:
        self.calls.append(("find_project", name_or_id, domain_id))
        if self.identity_forbidden:
            raise exceptions.ForbiddenException(message="403 identity")
        if name_or_id in self.projects_:
            return copy.deepcopy(self.projects_[name_or_id])
        matches = [p for p in self.projects_.values()
                   if p.name == name_or_id and (domain_id is None or p.domain_id == domain_id)]
        if len(matches) > 1:
            raise exceptions.DuplicateResource(f"More than one Project exists with the name '{name_or_id}'.")
        return copy.deepcopy(matches[0]) if matches else None

    def projects(self) -> list[Project]:
        self.calls.append(("projects",))
        if self.identity_forbidden or self.projects_forbidden:
            raise exceptions.ForbiddenException(message="403 identity")
        return [copy.deepcopy(p) for p in self.projects_.values()]

    def find_domain(self, name_or_id: str):
        for did, name in self.domains.items():
            if name_or_id in (did, name):
                return did, name
        return None

    def get_domain_name(self, domain_id: str):
        return self.domains.get(domain_id)

    # ================================================================== agents
    def agents(self, agent_type: str | None = None) -> list[Agent]:
        self.calls.append(("agents", agent_type))
        if not self.admin:
            raise exceptions.ForbiddenException(message="403 agents")
        if self.agents_hidden:
            return []
        return [copy.deepcopy(a) for a in self.agents_.values() if agent_type in (None, a.agent_type)]

    def hosting_agents(self, network_id: str) -> list[Agent]:
        self.calls.append(("hosting_agents", network_id))
        return [copy.deepcopy(self.agents_[a]) for a in self.bindings.get(network_id, [])]

    def remove_agent(self, agent_id: str, network_id: str) -> None:
        self.calls.append(("remove_agent", agent_id, network_id))
        bound = self.bindings.setdefault(network_id, [])
        if agent_id not in bound:
            raise exceptions.NotFoundException(message="NetworkNotHostedByDhcpAgent")
        bound.remove(agent_id)
        agent = self.agents_[agent_id]
        dev = expected_device_id(agent.host, network_id)
        for p in self.ports_.values():
            if p.network_id == network_id and p.device_id == dev:
                p.device_id = RESERVED_DHCP_PORT
                if self.down_on_remove:
                    p.status = "DOWN"
                self._bump(p)
        for hook in list(self.on_remove):
            hook(self, agent_id, network_id)

    def add_agent_binding(self, agent_id: str, network_id: str, adopt: bool = True) -> None:
        """Scheduler-side binding (used by hooks): bind + adopt like a real agent."""
        bound = self.bindings.setdefault(network_id, [])
        if agent_id not in bound:
            bound.append(agent_id)
        if adopt:
            self.adopt(agent_id, network_id)

    def adopt(self, agent_id: str, network_id: str) -> None:
        agent = self.agents_[agent_id]
        for p in self.ports_.values():
            if p.network_id == network_id and p.device_id == RESERVED_DHCP_PORT:
                p.device_id = expected_device_id(agent.host, network_id)
                p.binding_host_id = agent.host
                if self.active_delay_polls:
                    self._pending_active[p.id] = self.active_delay_polls
                else:
                    p.status = "ACTIVE"
                self._bump(p)
                return

    def add_agent(self, agent_id: str, network_id: str) -> None:
        self.calls.append(("add_agent", agent_id, network_id))
        agent = self.agents_.get(agent_id)
        if agent is None or agent.agent_type != DHCP_AGENT_TYPE or not agent.admin_state_up:
            raise exceptions.NotFoundException(message="InvalidDHCPAgent")
        bound = self.bindings.setdefault(network_id, [])
        if agent_id in bound:
            if self.auto_adopt:  # the agent re-added by the scheduler adopts on its own
                self.adopt(agent_id, network_id)
            raise exceptions.ConflictException(message="NetworkHostedByDHCPAgent")
        bound.append(agent_id)
        if self.auto_adopt:
            self.adopt(agent_id, network_id)
        for hook in list(self.on_add):
            hook(self, agent_id, network_id)

    # ================================================================== networks
    def _match(self, obj, filters: dict) -> bool:
        attr_map = {"provider_network_type": "network_type", "provider_physical_network": "physical_network",
                    "provider_segmentation_id": "segmentation_id"}
        for k, v in filters.items():
            if getattr(obj, attr_map.get(k, k)) != v:
                return False
        return True

    def networks(self, **filters) -> list[Network]:
        self.calls.append(("networks", tuple(sorted(filters.items()))))
        return [copy.deepcopy(n) for n in self.networks_.values() if self._match(n, filters)]

    def get_network(self, network_id: str) -> Network | None:
        n = self.networks_.get(network_id)
        return copy.deepcopy(n) if n else None

    def create_network(self, attrs: dict) -> Network:
        self.calls.append(("create_network", copy.deepcopy(attrs)))
        if "tags" in attrs and (self.reject_tags_in_post or "tag-creation" not in self.ext):
            raise exceptions.BadRequestException(message="Attribute 'tags' not allowed in POST")
        mtu = attrs.get("mtu")
        if mtu and mtu > self.physnet_mtu:
            raise exceptions.BadRequestException(
                message=f"Invalid input for operation: Requested MTU is too big, maximum is {self.physnet_mtu}.")
        for n in self.networks_.values():
            if (n.network_type, n.physical_network, n.segmentation_id) == (
                    attrs.get("provider_network_type"), attrs.get("provider_physical_network"),
                    attrs.get("provider_segmentation_id")):
                raise exceptions.ConflictException(message="VlanIdInUse")
        n = Network(id=uid(), name=attrs.get("name", ""), project_id=attrs.get("project_id"),
                    admin_state_up=attrs.get("is_admin_state_up", True),
                    network_type=attrs.get("provider_network_type"),
                    physical_network=attrs.get("provider_physical_network"),
                    segmentation_id=attrs.get("provider_segmentation_id"), shared=attrs.get("is_shared", False),
                    router_external=attrs.get("is_router_external", False), mtu=mtu or self.physnet_mtu,
                    port_security_enabled=attrs.get("is_port_security_enabled", True),
                    description=attrs.get("description", ""), tags=list(attrs.get("tags") or []),
                    vlan_transparent=attrs.get("is_vlan_transparent"), dns_domain=attrs.get("dns_domain"),
                    created_at=iso(self.clock.time()))
        self.networks_[n.id] = n
        self.bindings[n.id] = []
        if self.ovn:
            self._metadata_port(n)
        return copy.deepcopy(n)

    def delete_network(self, network_id: str) -> None:
        self.calls.append(("delete_network", network_id))
        if network_id not in self.networks_:
            raise exceptions.NotFoundException(message="NetworkNotFound")
        ports = [p for p in self.ports_.values() if p.network_id == network_id]
        busy = [p for p in ports if p.device_owner not in AUTO_DELETE_OWNERS]
        if busy:
            raise exceptions.ConflictException(message=f"NetworkInUse: {len(busy)} ports")
        for p in ports:
            del self.ports_[p.id]
        for s in [s for s in self.subnets_.values() if s.network_id == network_id]:
            del self.subnets_[s.id]
        del self.networks_[network_id]

    # ================================================================== subnets
    def subnets_of(self, network_id: str) -> list[Subnet]:
        return [copy.deepcopy(s) for s in self.subnets_.values() if s.network_id == network_id]

    def subnets(self, **filters) -> list[Subnet]:
        return [copy.deepcopy(s) for s in self.subnets_.values() if self._match(s, filters)]

    def get_subnet(self, subnet_id: str) -> Subnet | None:
        s = self.subnets_.get(subnet_id)
        return copy.deepcopy(s) if s else None

    def _allocated(self, subnet_id: str) -> set[str]:
        return {f["ip_address"] for p in self.ports_.values() for f in p.fixed_ips if f["subnet_id"] == subnet_id}

    def _alloc_from_pool(self, s: Subnet) -> str:
        used = self._allocated(s.id)
        for pool in s.allocation_pools:
            a, b = ipaddress.ip_address(pool["start"]), ipaddress.ip_address(pool["end"])
            for i in range(int(a), int(b) + 1):
                ip = str(ipaddress.ip_address(i))
                if ip not in used:
                    return ip
        raise exceptions.ConflictException(
            message=f"IpAddressGenerationFailure: No more IP addresses available on network {s.network_id}.")

    def create_subnet(self, attrs: dict) -> Subnet:
        self.calls.append(("create_subnet", copy.deepcopy(attrs)))
        if "tags" in attrs and (self.reject_tags_in_post or "tag-creation" not in self.ext):
            raise exceptions.BadRequestException(message="Attribute 'tags' not allowed in POST")
        for key in ("ipv6_ra_mode", "ipv6_address_mode"):  # real Neutron: explicit null is a 400
            if key in attrs and attrs[key] is None:
                raise exceptions.BadRequestException(
                    message=f"Invalid input for {key}. Reason: None is not in valid_values.")
        net_id = attrs["network_id"]
        cidr = ipaddress.ip_network(attrs["cidr"], strict=False)
        for other in self.subnets_.values():
            if other.network_id == net_id and ipaddress.ip_network(other.cidr).overlaps(cidr):
                raise exceptions.BadRequestException(message="overlapping cidr")
        gw = attrs["gateway_ip"] if "gateway_ip" in attrs else str(cidr.network_address + 1)
        pools = attrs.get("allocation_pools") or [
            {"start": str(cidr.network_address + 2), "end": str(cidr.broadcast_address - 1)}]
        for pool in pools:
            for key in ("start", "end"):
                ip = ipaddress.ip_address(pool[key])
                if ip not in cidr or int(ip) in (int(cidr.network_address), int(cidr.broadcast_address)):
                    raise exceptions.BadRequestException(message="pool outside cidr")
            if gw and int(ipaddress.ip_address(pool["start"])) <= int(ipaddress.ip_address(gw)) <= int(
                    ipaddress.ip_address(pool["end"])):
                raise exceptions.BadRequestException(message="GatewayConflictWithAllocationPools")
        s = Subnet(id=uid(), network_id=net_id, cidr=str(cidr), name=attrs.get("name", ""),
                   ip_version=attrs.get("ip_version", 4), gateway_ip=gw, enable_dhcp=attrs.get("is_dhcp_enabled", True),
                   allocation_pools=[dict(p) for p in pools], dns_nameservers=list(attrs.get("dns_nameservers") or []),
                   host_routes=list(attrs.get("host_routes") or []),
                   service_types=list(attrs.get("service_types") or []), description=attrs.get("description", ""),
                   ipv6_ra_mode=attrs.get("ipv6_ra_mode"), ipv6_address_mode=attrs.get("ipv6_address_mode"),
                   tags=list(attrs.get("tags") or []), project_id=attrs.get("project_id"))
        self.subnets_[s.id] = s
        self.networks_[net_id].subnet_ids.append(s.id)
        for hook in list(self.on_create_subnet):
            hook(self, s)
        if self.ovn and s.enable_dhcp and s.ip_version == 4:
            meta = [p for p in self.ports_.values() if p.network_id == net_id
                    and p.device_owner == "network:distributed"]
            if meta:
                try:
                    ip = self._alloc_from_pool(s)
                except exceptions.ConflictException:
                    del self.subnets_[s.id]  # ML2 deletes the subnet when postcommit fails
                    self.networks_[net_id].subnet_ids.remove(s.id)
                    raise
                meta[0].fixed_ips.append({"subnet_id": s.id, "ip_address": ip})
                self._bump(meta[0])
        return copy.deepcopy(s)

    def update_subnet_pools(self, subnet_id: str, pools: list) -> Subnet:
        self.calls.append(("update_subnet_pools", subnet_id, copy.deepcopy(pools)))
        s = self.subnets_[subnet_id]
        s.allocation_pools = copy.deepcopy(pools)
        if self.ovn and s.enable_dhcp:
            meta = next(p for p in self.ports_.values() if p.network_id == s.network_id
                        and p.device_owner == "network:distributed")
            if not any(f['subnet_id'] == s.id for f in meta.fixed_ips):
                meta.fixed_ips.append({'subnet_id':s.id, 'ip_address':self._alloc_from_pool(s)})
        return copy.deepcopy(s)

    def delete_subnet(self, subnet_id: str) -> None:
        self.calls.append(("delete_subnet", subnet_id))
        s = self.subnets_.get(subnet_id)
        if s is None:
            raise exceptions.NotFoundException(message="SubnetNotFound")
        for p in self.ports_.values():
            if any(f["subnet_id"] == subnet_id for f in p.fixed_ips):
                if p.device_owner not in AUTO_DELETE_OWNERS:
                    raise exceptions.ConflictException(message="SubnetInUse")
        for p in self.ports_.values():
            p.fixed_ips = [f for f in p.fixed_ips if f["subnet_id"] != subnet_id]
        del self.subnets_[subnet_id]
        self.networks_[s.network_id].subnet_ids.remove(subnet_id)

    # ================================================================== ports
    def ports_of(self, network_id: str, device_owner: str | None = None, device_id: str | None = None) -> list[Port]:
        self.calls.append(("ports_of", network_id, device_owner, device_id))
        out = []
        for p in self.ports_.values():
            if p.network_id != network_id:
                continue
            if device_owner and p.device_owner != device_owner:
                continue
            if device_id and p.device_id != device_id:
                continue
            out.append(copy.deepcopy(p))
        return out

    def get_port(self, port_id: str) -> Port | None:
        self.calls.append(("get_port", port_id))
        p = self.ports_.get(port_id)
        if p is None:
            return None
        if p.id in self._pending_active:
            self._pending_active[p.id] -= 1
            if self._pending_active[p.id] <= 0:
                del self._pending_active[p.id]
                p.status = "ACTIVE"
                self._bump(p)
        return copy.deepcopy(p)

    def update_fixed_ips(self, port_id: str, fixed_ips: list, revision: int | None) -> Port:
        self.calls.append(("update_fixed_ips", port_id, copy.deepcopy(fixed_ips), revision))
        if self.fail_update:
            raise self.fail_update.pop(0)
        p = self.ports_[port_id]
        if revision is not None and revision != p.revision_number:
            raise exceptions.PreconditionFailedException(message="revision mismatch")
        for f in fixed_ips:
            s = self.subnets_[f["subnet_id"]]
            ip = ipaddress.ip_address(f["ip_address"])
            if ip not in ipaddress.ip_network(s.cidr):
                raise exceptions.BadRequestException(message="InvalidIpForSubnet")
            for other in self.ports_.values():
                if other.id != port_id and any(g["subnet_id"] == f["subnet_id"] and g["ip_address"] == f["ip_address"]
                                               for g in other.fixed_ips):
                    raise exceptions.ConflictException(
                        message=f"IP address {f['ip_address']} already allocated in subnet {s.id}")
        p.fixed_ips = [dict(f) for f in fixed_ips]
        self._bump(p)
        for hook in list(self.on_update):
            hook(self, port_id)
        return copy.deepcopy(p)

    def create_port(self, network_id: str, fixed_ips: list | None = None, owner: str = "compute:nova") -> Port:
        """Test helper (the tool never creates ports): IPAM-like allocation."""
        net = self.networks_[network_id]
        if fixed_ips:
            ips = [(self.subnets_[f["subnet_id"]], f["ip_address"]) for f in fixed_ips]
        else:
            subs = [s for s in self.subnets_.values() if s.network_id == network_id and s.ip_version == 4]
            ips = [(s, self._alloc_from_pool(s)) for s in subs]
        return self.add_port(net, ips, owner=owner)

    # ================================================================== tags / ext / quota
    def set_tags(self, kind: str, resource_id: str, tags: list[str]) -> None:
        self.calls.append(("set_tags", kind, resource_id, list(tags)))
        store = self.networks_ if kind == "network" else self.subnets_
        store[resource_id].tags = list(tags)

    def extension_aliases(self) -> set[str]:
        return set(self.ext)

    def quota_details(self, project_id: str) -> dict:
        if project_id in self.quotas:
            return copy.deepcopy(self.quotas[project_id])
        used_n = sum(1 for n in self.networks_.values() if n.project_id == project_id)
        used_s = sum(1 for s in self.subnets_.values() if s.project_id == project_id)
        used_p = sum(1 for p in self.ports_.values() if p.project_id == project_id)
        return {"network": {"limit": 100, "used": used_n}, "subnet": {"limit": 100, "used": used_s},
                "port": {"limit": 500, "used": used_p}}

    def update_quota(self, project_id: str, limits: dict[str, int]) -> None:
        self.calls.append(("update_quota", project_id, copy.deepcopy(limits)))
        q = self.quotas.setdefault(project_id, self.quota_details(project_id))
        for resource, limit in limits.items():
            q[resource]["limit"] = limit


def ovn_controller(cloud: FakeCloud, host: str = "ovn1") -> Agent:
    cloud.new_agent(host, agent_type="OVN Metadata agent")
    return cloud.new_agent(host, agent_type=OVN_CONTROLLER_AGENT_TYPE)
