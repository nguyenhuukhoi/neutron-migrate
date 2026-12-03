"""dhcp-move preflight (DESIGN-V2 §6) and dry-run impact warnings (§11)."""

from __future__ import annotations

from neutron_migrate import journal as jmod
from neutron_migrate.display import Issue, label
from neutron_migrate.dhcpmove.inventory import (
    ROUTER_INTERFACE_OWNERS,
    NetInventory,
    agent_for_device,
    expected_device_id,
)

HEARTBEAT_MAX_AGE = 75.0  # agent_down_time default (neutron conf/agent/database/agents_db.py)


def agent_hostname_issues(agents: list) -> list[Issue]:
    """F12 (review): the device_id derives from the short hostname, so two DHCP agents with the
    same short hostname make the port -> agent mapping ambiguous."""
    by_short: dict[str, list] = {}
    for a in agents:
        by_short.setdefault((a.host or "").split(".")[0], []).append(a)
    out = []
    for short, group in sorted(by_short.items()):
        if len(group) > 1:
            who = ", ".join(f"{a.host} ({a.id})" for a in group)
            out.append(Issue("ERROR", f"DHCP agents {who} share the short hostname '{short}': DHCP port device_id "
                                      "is ambiguous"))
    return out


def agent_problem(agent, now: float, max_age: float = HEARTBEAT_MAX_AGE) -> str | None:
    """F9: alive, admin_state_up and a recent heartbeat."""
    if agent is None:
        return "DHCP agent not found"
    if not agent.alive:
        return f"DHCP agent on {agent.host} is not alive"
    if not agent.admin_state_up:
        return f"DHCP agent on {agent.host} is admin-down"
    ts = jmod.parse_iso(agent.heartbeat_at)
    if ts is not None and now - ts > max_age:
        return (f"DHCP agent on {agent.host}: last heartbeat {agent.heartbeat_at} UTC is "
                f"{now - ts:.0f}s old (> --heartbeat-max-age {max_age:g}s; check clock skew too)")
    return None


def check_network(inv: NetInventory, agents: list, entries: list[dict], now: float,
                  owned_ports: set[str] | None = None, max_age: float = HEARTBEAT_MAX_AGE) -> list[Issue]:
    owned_ports = owned_ports or set()
    issues: list[Issue] = []
    net = inv.network
    nlabel = label(net.name, net.id)

    if not net.admin_state_up:  # F5
        issues.append(Issue("ERROR", "network admin_state_up=False: DHCP agents will not configure it",
                            network=nlabel))
    for s in inv.subnets:  # F6
        if s.segment_id:
            issues.append(Issue("ERROR", f"routed network: subnet has segment_id {s.segment_id}",
                                network=nlabel, subnet=label(s.name, s.id)))
    for p in inv.reserved_ports:  # F7
        if p.id in owned_ports:
            continue
        ips = ", ".join(f["ip_address"] for f in p.fixed_ips) or "-"
        issues.append(Issue("ERROR", f"port is reserved_dhcp_port (IPs {ips}): an agent was removed from this "
                                     "network earlier; re-add it (openstack network agent add network --dhcp "
                                     f"<agent> {net.id}) before running", network=nlabel, port=p.id))

    hosting_ids = {a.id for a in inv.hosting}
    agents_with_port = set()
    for p in inv.dhcp_ports:  # F8
        a = agent_for_device(agents, p.device_id, net.id)
        if a is None:
            issues.append(Issue("ERROR", f"orphan DHCP port: device_id {p.device_id} matches no DHCP agent",
                                network=nlabel, port=label(p.name, p.id)))
            continue
        if a.id not in hosting_ids:
            issues.append(Issue("ERROR", f"orphan DHCP port: agent on {a.host} does not host this network",
                                network=nlabel, port=label(p.name, p.id)))
            continue
        agents_with_port.add(a.id)
    for a in inv.hosting:
        if a.id not in agents_with_port and expected_device_id(a.host, net.id) not in {
                e["agent"]["device_id"] for e in entries if e["port_id"] in owned_ports}:
            issues.append(Issue("WARN", f"agent on {a.host} hosts the network but has no DHCP port: skipped",
                                network=nlabel))

    by_id = {a.id: a for a in agents}
    for e in entries:  # F9
        if e["network_id"] != net.id or e["apply"]["step"] in ("skipped", "applied"):
            continue
        problem = agent_problem(by_id.get(e["agent"]["id"]), now, max_age)
        if problem:
            issues.append(Issue("ERROR", problem, network=nlabel, port=label(e.get("port_name"), e["port_id"])))

    n_agents = len(agents_with_port | {e["agent"]["id"] for e in entries
                                       if e["network_id"] == net.id and e["port_id"] in owned_ports})
    if n_agents == 1 and any(e["network_id"] == net.id and e["apply"]["step"] != "skipped" for e in entries):
        issues.append(Issue("WARN", "single DHCP agent: DHCP gap while it is removed/added (measured as "
                                    "gap_seconds)", network=nlabel))  # F10
    if (net.network_type or "") in ("flat", "vlan"):  # F13
        issues.append(Issue("WARN", f"provider {net.network_type} network: physical devices may use the top "
                                    "addresses; consider --exclude", network=nlabel))
    return issues


def impact_lines(inv: NetInventory, entries: list[dict]) -> list[str]:
    """Dry-run impact (H3): what the API knows; what it cannot know is printed as unknown."""
    lines = []
    changing = [e for e in entries if e["network_id"] == inv.network.id and e["apply"]["step"] != "skipped"]
    changed_subnets = []
    for e in changing:
        before = {f["subnet_id"]: f["ip_address"] for f in e["before"]}
        for f in e["after"]:
            if before.get(f["subnet_id"]) != f["ip_address"] and f["subnet_id"] not in changed_subnets:
                changed_subnets.append(f["subnet_id"])
    n_dhcp = len(inv.dhcp_ports)
    for sid in changed_subnets:
        s = inv.subnet(sid)
        if s is None:
            continue
        vm_ports = [p for p in inv.ports if (p.device_owner or "").startswith("compute:")
                    and any(f["subnet_id"] == sid for f in p.fixed_ips)]
        if s.ip_version == 6:
            lines.append(f"IMPACT {label(inv.network.name, inv.network.id)}/{label(s.name, s.id)}: "
                         f"{len(vm_ports)} VM ports; DHCPv6 service is cycled; verify DHCPv6 renew, DNS, "
                         "RA/default route and IPv6 metadata separately. IPv4 lease/metadata-route assumptions "
                         "do not apply. Run off-hours.")
            continue
        isolated = not any(p.device_owner in ROUTER_INTERFACE_OWNERS and
                           any(f["subnet_id"] == sid and f["ip_address"] == s.gateway_ip for f in p.fixed_ips)
                           for p in inv.ports)
        parts = [f"{len(vm_ports)} VM ports"]
        if isolated:
            parts.append("subnet isolated -> metadata route (169.254.169.254 via DHCP IP) if "
                         "enable_isolated_metadata/force_metadata (unknown, check dhcp_agent.ini)")
        else:
            parts.append("router on gateway -> metadata route only if force_metadata (unknown, check "
                         "dhcp_agent.ini)")
        if not s.dns_nameservers and n_dhcp >= 2:
            parts.append(f"no dns_nameservers and {n_dhcp} DHCP ports -> VMs use DHCP IPs as DNS")
        parts.append("DNS/metadata/server-id may point to old DHCP IP until lease renew (T1 = lease/2, "
                     "default 86400 s => up to 12 h; REBIND at T2 reaches new server; dhcp_lease_duration "
                     "unknown, check dhcp_agent.ini)")
        lines.append(f"IMPACT {label(inv.network.name, inv.network.id)}/{label(s.name, s.id)}: "
                     + "; ".join(parts) + ". Run off-hours; on VMs: dhclient -r && dhclient.")
    return lines
