"""Target IP plan for every DHCP-agent port of a network (DESIGN-V2 §5).

One journal entry per DHCP port. ``after`` keeps every non-planned fixed IP unchanged
(non-selected IPv6, DHCP-disabled subnets, host prefixes), so PUT keeps all fixed IPs.
"""

from __future__ import annotations

import ipaddress

from neutron_migrate import ipplan
from neutron_migrate.display import Issue, label
from neutron_migrate.dhcpmove.inventory import NetInventory, agent_for_device

ROLLBACKABLE = ("ip_updated", "removed", "added", "applied_api_only", "applied")


def eligible_subnets(inv: NetInventory, issues: list[Issue] | None = None, include_ipv6: bool = False) -> dict:
    """IPv4 and optionally stateful IPv6 subnets with DHCP enabled and usable addresses."""
    out = {}
    dhcp_subnets = {f["subnet_id"] for p in inv.dhcp_ports for f in p.fixed_ips}
    net_label = label(inv.network.name, inv.network.id)
    for s in inv.subnets:
        sub_label = label(s.name, s.id)
        if s.ip_version != 4 and not include_ipv6:
            if issues is not None:
                issues.append(Issue("WARN", f"IPv6 out of scope: subnet {s.cidr} skipped, its DHCP IPs stay",
                                    network=net_label, subnet=sub_label))
            continue
        if s.ip_version == 6:
            if s.ipv6_ra_mode and s.ipv6_ra_mode != s.ipv6_address_mode:
                if issues is not None:
                    issues.append(Issue("ERROR", "inconsistent IPv6 RA/address modes", network=net_label,
                                        subnet=sub_label))
                continue
            if issues is not None:
                issues.append(Issue("INFO", f"IPv6 mode={s.ipv6_address_mode or 'unset'}, RA={s.ipv6_ra_mode or 'unset'}",
                                    network=net_label, subnet=sub_label))
            if s.ipv6_address_mode in ("slaac", "dhcpv6-stateless"):
                if issues is not None:
                    issues.append(Issue("INFO", "auto-addressed IPv6: DHCP IPs preserved, no relocation",
                                        network=net_label, subnet=sub_label))
                continue
            if s.enable_dhcp and s.ipv6_address_mode != "dhcpv6-stateful":
                if issues is not None:
                    issues.append(Issue("ERROR", "IPv6 DHCP mode unset or unsupported: cannot relocate safely",
                                        network=net_label, subnet=sub_label))
                continue
        if not s.enable_dhcp:
            if issues is not None and s.id in dhcp_subnets:
                issues.append(Issue("INFO", "enable_dhcp=False: subnet skipped", network=net_label,
                                    subnet=sub_label))
            continue
        if ipplan.last_usable(ipaddress.ip_network(s.cidr, strict=False)) is None:
            if issues is not None:
                issues.append(Issue("WARN", f"host subnet {s.cidr} has no assignable address: skipped",
                                    network=net_label, subnet=sub_label))
            continue
        out[s.id] = s
    return out


def build_occ(inv: NetInventory, subnets: dict, exclude) -> dict:
    return ipplan.build_occupied(inv.ports, list(subnets.values()), exclude)


def plan_port(port, inv: NetInventory, subnets: dict, occ: dict, issues: list[Issue]) -> dict | None:
    """Compute after/why for one port, reserving its targets in ``occ``. None if no address."""
    after, why, occupant = [], {}, {}
    ok = True
    for f in port.fixed_ips:
        sid = f["subnet_id"]
        if sid not in subnets:
            after.append(dict(f))
            continue
        o = occ[sid]
        self_ip = ipplan.ip_int(f["ip_address"])
        target = ipplan.pick(o, self_ip=self_ip, self_port_id=port.id)
        last = ipplan.last_occupant(o)
        if last:
            occupant[sid] = last
        if target is None:
            issues.append(Issue("ERROR", f"no assignable address in {subnets[sid].cidr} "
                                         f"({ipplan.why_not_last(o, None)})",
                                network=label(inv.network.name, inv.network.id),
                                subnet=label(subnets[sid].name, sid), port=label(port.name, port.id)))
            ok = False
            after.append(dict(f))
            continue
        why[sid] = ipplan.why_not_last(o, target)
        after.append({"subnet_id": sid, "ip_address": ipplan.ip_str(target, o.net.version)})
        if target != self_ip:
            o.add(target, {"kind": "dhcp-plan", "port_id": port.id, "port_name": port.name or "",
                           "device_owner": port.device_owner})
    if not ok:
        return None
    return {"after": after, "why_not_last": why, "last_ip_occupant": occupant}


def new_entry(inv: NetInventory, port, agent, project_name: str, planned: dict) -> dict:
    return {
        "network_id": inv.network.id,
        "network_name": inv.network.name,
        "project_id": inv.network.project_id,
        "project_name": project_name,
        "port_id": port.id,
        "port_name": port.name,
        "agent": {"id": agent.id, "host": agent.host, "device_id": port.device_id},
        "hosting_agents_before": sorted(a.id for a in inv.hosting),
        "subnet_names": {s.id: s.name for s in inv.subnets},
        "subnet_cidrs": {s.id: s.cidr for s in inv.subnets},
        "before": [dict(f) for f in port.fixed_ips],
        "after": planned["after"],
        "last_ip_occupant": planned["last_ip_occupant"],
        "why_not_last": planned["why_not_last"],
        "revision_before": port.revision_number,
        "revision_after": None,
        "apply": {"step": "pending", "removed_at": None, "added_at": None, "active_at": None,
                  "gap_seconds": None, "verify_cmd_rc": None, "error": None},
        "rollback": {"step": None},
        "history": [],
    }


def plan_network(inv: NetInventory, agents: list, exclude, project_name: str,
                 issues: list[Issue], include_ipv6: bool = False) -> list[dict]:
    subnets = eligible_subnets(inv, issues, include_ipv6)
    occ = build_occ(inv, subnets, exclude)
    issues.extend(ipplan.covering_issues(occ, subnets, label(inv.network.name, inv.network.id)))
    entries = []

    def order(p):
        a = agent_for_device(agents, p.device_id, inv.network.id)
        return (a.host if a else "~", p.id)

    for port in sorted(inv.dhcp_ports, key=order):
        present = {f["subnet_id"] for f in port.fixed_ips}
        missing = [s for s in subnets.values() if s.ip_version == 6 and s.id not in present]
        if missing:
            for s in missing:
                issues.append(Issue("ERROR", "stateful IPv6 DHCP address not allocated on this port yet; "
                                    "wait for DHCP agent subnet resync and rerun", network=label(inv.network.name, inv.network.id),
                                    subnet=label(s.name, s.id), port=label(port.name, port.id)))
            continue
        agent = agent_for_device(agents, port.device_id, inv.network.id)
        planned = plan_port(port, inv, subnets, occ, issues)
        if agent is None or planned is None:
            continue  # orphan port: reported by preflight F8
        e = new_entry(inv, port, agent, project_name, planned)
        if e["after"] == e["before"]:
            e["apply"]["step"] = "skipped"
        entries.append(e)
    return entries


def replan_entries(inv: NetInventory, entries: list[dict], todo: list[dict], exclude,
                   issues: list[Issue], include_ipv6: bool = False) -> None:
    """Recompute ``todo`` entries in place against live state (resume of pending entries,
    409 replan). Targets of every other entry of the network count as 'dhcp-plan'."""
    subnets = eligible_subnets(inv, issues, include_ipv6)
    occ = build_occ(inv, subnets, exclude)
    issues.extend(ipplan.covering_issues(occ, subnets, label(inv.network.name, inv.network.id)))
    todo_ids = {e["port_id"] for e in todo}
    for e in entries:
        if e["network_id"] != inv.network.id or e["port_id"] in todo_ids:
            continue
        for f in e["after"]:
            if f["subnet_id"] in occ:
                occ[f["subnet_id"]].add(ipplan.ip_int(f["ip_address"]),
                                        {"kind": "dhcp-plan", "port_id": e["port_id"],
                                         "port_name": e.get("port_name") or "", "device_owner": "network:dhcp"})
    by_id = {p.id: p for p in inv.ports}
    for e in todo:
        port = by_id.get(e["port_id"])
        if port is None:
            continue
        planned = plan_port(port, inv, subnets, occ, issues)
        if planned is None:
            continue
        e["before"] = [dict(f) for f in port.fixed_ips]
        e["after"] = planned["after"]
        e["why_not_last"] = planned["why_not_last"]
        e["last_ip_occupant"] = planned["last_ip_occupant"]
        e["revision_before"] = port.revision_number
