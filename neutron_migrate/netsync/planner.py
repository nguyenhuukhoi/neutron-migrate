"""net-sync inventory + preflight + plan (DESIGN-NETSYNC §3-§7, preflight §6 P2-P13)."""

from __future__ import annotations

import dataclasses
import ipaddress

from neutron_migrate import ipplan
from neutron_migrate import journal as jmod
from neutron_migrate.display import Issue, label, name_and_id
from neutron_migrate.netsync import attrs as attrs_mod
from neutron_migrate.netsync import mapping as mapping_mod
from neutron_migrate.netsync import match as match_mod
from neutron_migrate.netsync import metadata_ip
from neutron_migrate.netsync.metadata_ip import DISTRIBUTED_OWNER


def pools_text(pools) -> str:
    out = []
    for p in pools or []:
        out.append(p["start"] if p["start"] == p["end"] else f"{p['start']}-{p['end']}")
    return ", ".join(out) or "-"


def single_pool(ip: str | None) -> list[dict]:
    return [{"start": ip, "end": ip}] if ip else []


def ovn_agent_issues(agents) -> list[Issue]:
    """P2: the dest must look like ML2/OVN. A chassis reports 'OVN Controller agent' or, when it
    is a gateway chassis (e.g. a kolla all-in-one), 'OVN Controller Gateway agent'. The metadata
    port only matters if an OVN metadata agent ('OVN Metadata agent' / 'OVN Neutron agent') runs."""
    from neutron_migrate.neutron_ops import OVN_CONTROLLER_AGENT_TYPES, OVN_METADATA_AGENT_TYPES

    controllers = [a for a in agents if a.agent_type in OVN_CONTROLLER_AGENT_TYPES and a.alive]
    metadata = [a for a in agents if a.agent_type in OVN_METADATA_AGENT_TYPES and a.alive]
    if not controllers:
        return [Issue("WARN", "dest has no alive 'OVN Controller agent' / 'OVN Controller Gateway agent': no "
                              "network:distributed port expected; verify step will only check pool")]
    if not metadata:
        return [Issue("WARN", "dest has no alive 'OVN Metadata agent' / 'OVN Neutron agent': the metadata port "
                              "may be missing (ovn_metadata_enabled?); verify checks it only if present")]
    return []


def extension_issues(exts: set[str], need_vlan_transparent: bool) -> list[Issue]:
    out = []
    if "provider" not in exts:
        out.append(Issue("ERROR", "dest lacks the 'provider' extension"))
    if "standard-attr-tag" not in exts:
        out.append(Issue("ERROR", "dest lacks tag support (standard-attr-tag): cannot mark created resources"))
    if need_vlan_transparent and "vlan-transparent" not in exts:
        out.append(Issue("ERROR", "a source network is vlan_transparent but dest lacks 'vlan-transparent'"))
    return out


def metadata_clash(src_ports, sub, metadata_ip: str | None) -> str | None:
    """Why an existing dest metadata IP is also alive on the source L2 (fixed IP, allowed address
    pair or gateway of the source subnet), or None."""
    if not metadata_ip:
        return None
    occ = ipplan.build_occupied(src_ports, [sub], (), cloud="SOURCE").get(sub.id)
    if occ is None:
        return None
    ip = ipplan.ip_int(metadata_ip)
    rec = occ.record_for(ip) if ip in occ else None
    if rec is None or rec.get("kind") == "exclude":
        return None
    return ipplan.explain(ip, rec, occ.net.version)


def pool_size(pools) -> int:
    total = 0
    for p in pools or []:
        try:
            total += int(ipaddress.ip_address(p["end"])) - int(ipaddress.ip_address(p["start"])) + 1
        except (KeyError, ValueError):
            continue
    return total


def predicted_ports(ports, dhcp_entries: list[dict]):
    """Source ports with each DHCP port that will be relocated holding its target fixed IPs."""
    after = {e["port_id"]: e["after"] for e in dhcp_entries or [] if e["apply"]["step"] != "skipped"}
    if not after:
        return ports
    return [dataclasses.replace(p, fixed_ips=[dict(f) for f in after[p.id]]) if p.id in after else p for p in ports]


def dns_issue(net, sub) -> Issue:
    """Lab OBS-NS7: without dns_nameservers, source VMs use the dnsmasq DHCP port IPs as DNS while
    dest OVN hands out its own default (seen on the lab: dns_server={127.0.0.53})."""
    return Issue("WARN", f"source subnet {label(sub.name, sub.id)} has no dns_nameservers: on the source VMs use the "
                         "DHCP port IPs as DNS (dnsmasq), on the dest OVN will hand out its default (ml2 [ovn] "
                         "dns_servers or the neutron-server host resolv.conf, e.g. 127.0.0.53). Set dns_nameservers "
                         "on the source subnet before syncing, or configure [ovn] dns_servers on the dest.",
                 network=label(net.name, net.id), subnet=label(sub.name, sub.id))


def host_route_issues(net, sub, ports) -> list[Issue]:
    """WARN when a copied host_route points at a source DHCP/router port, which net-sync does not
    create on dest (review F11)."""
    service = {}
    for p in ports:
        if p.device_owner == "network:dhcp" or (p.device_owner or "").startswith("network:router"):
            for f in p.fixed_ips:
                service.setdefault(f["ip_address"], p)
    out = []
    for r in sub.host_routes or []:
        p = service.get(r.get("nexthop"))
        if p is not None:
            out.append(Issue("WARN", f"host_route {r.get('destination')} via {r.get('nexthop')}: nexthop is SOURCE "
                                     f"port {name_and_id(p.name, p.id)} ({p.device_owner}) which net-sync does not create on "
                                     "dest", network=label(net.name, net.id), subnet=label(sub.name, sub.id)))
    return out


def plan(src_ops, dst_ops, sel, *, dst_physnet: str, skip_first: int, exclude, project_map: dict,
         journal: jmod.Journal | None = None, include_ipv6: bool = False,
         auto_quota: bool = False, dhcp_planner=None) -> tuple[list[dict], list[Issue], list[list[str]]]:
    """Return (journal network entries, issues, extra table rows for networks not journaled).

    ``dhcp_planner(net, action)`` returns the DHCP relocation entries planned for a network that
    will be created (DESIGN-NETSYNC-DHCPMOVE §4): the metadata IP is chosen as if those DHCP
    ports already sat at their targets."""
    issues: list[Issue] = []
    extra_rows: list[list[str]] = []
    exts = dst_ops.extension_aliases()
    issues.extend(extension_issues(exts, any(n.vlan_transparent for n in sel.networks)))

    dst_projects = mapping_mod.resolve(src_ops, dst_ops, [n.project_id for n in sel.networks], project_map, issues)
    physnet_nets = [n for n in dst_ops.networks(provider_physical_network=dst_physnet)]
    j_entries = {e["src"]["id"]: e for e in (journal.data["networks"] if journal else [])}
    j_created = jmod.parse_iso(journal.data.get("created_at")) if journal else None

    entries: list[dict] = []
    for net in sel.networks:
        nl = label(net.name, net.id)
        subnets = src_ops.subnets_of(net.id)
        selected = [s for s in subnets if s.ip_version == 4 or include_ipv6]
        v4 = [s for s in selected if s.ip_version == 4]
        for s in subnets:
            if s.ip_version != 4 and not include_ipv6:
                issues.append(Issue("WARN", f"IPv6 subnet {s.cidr} skipped (out of scope)", network=nl,
                                    subnet=label(s.name, s.id)))
        src_project = sel.project_name(net.project_id)
        dp = dst_projects.get(net.project_id)
        if not selected:
            issues.append(Issue("WARN", "no IPv4 subnet: network skipped", network=nl))
            extra_rows.append([f"{src_project} -> {dp.name if dp else '?'}", nl, match_mod.vlan_text(net),
                               str(net.mtu or "-"), "skip (IPv6 only)", "-", "-", "-", "-", "-", "-", "-"])
            continue
        if match_mod.not_vlan(net):
            issues.append(Issue("WARN", f"network type {net.network_type}: skipped (net-sync handles vlan only)",
                                network=nl))
            extra_rows.append([f"{src_project} -> {dp.name if dp else '?'}", nl, net.network_type,
                               str(net.mtu or "-"), "skip (not vlan)", "-", "-", "-", "-", "-", "-", "-"])
            continue
        src_issues = match_mod.source_issues(net, dst_physnet)
        for s in selected:
            src_issues.extend(attrs_mod.subnet_issues(s, nl))
        if any(s.ip_version == 6 for s in selected) and net.mtu and net.mtu < 1280:
            src_issues.append(Issue("ERROR", "IPv6 requires network MTU >= 1280", network=nl))
        issues.extend(src_issues)
        if any(i.is_error for i in src_issues):
            extra_rows.append([f"{src_project} -> {dp.name if dp else '?'}", nl, match_mod.vlan_text(net),
                               str(net.mtu or "-"), "error", "-", "-", "-", "-", "-", "-", "-"])
            continue

        m = match_mod.match(dst_ops, net, [s.cidr for s in selected], dst_physnet, j_entries.get(net.id), j_created,
                            include_ipv6=include_ipv6, expected_project_id=dp.id if dp else None)
        issues.extend(m.issues)
        ports = src_ops.ports_of(net.id)
        # relocate only for a network this run creates: a journaled 'skip' entry comes back from match as
        # 'resume' (its dest id is in the journal) and must stay untouched (D2)
        je = j_entries.get(net.id)
        creates = m.action == "create" or (m.action == "resume" and (je or {}).get("action") != "skip")
        dhcp_entries = dhcp_planner(net, m.action) if dhcp_planner is not None and creates else []
        predicted = predicted_ports(ports, dhcp_entries)
        for s in v4:
            issues.extend(host_route_issues(net, s, ports))
            if not s.dns_nameservers and m.action != "skip":
                issues.append(dns_issue(net, s))
        dst_ports = dst_ops.ports_of(m.dst.id) if m.dst is not None else []
        choices = metadata_ip.choose_all(predicted, selected, dst_ports, exclude, skip_first, nl, issues)

        net_attrs, net_tags = attrs_mod.network_attrs(net, dp.id if dp else None, dst_physnet, exts, issues)
        entry = {
            "src": {"id": net.id, "name": net.name, "project_id": net.project_id, "vlan": net.segmentation_id,
                    "type": net.network_type, "physnet": net.physical_network, "mtu": net.mtu},
            "src_project_name": src_project,
            "dst_project_name": dp.name if dp else None,
            "action": m.action,
            "dst": {"id": m.dst.id if m.dst is not None else None, "project_id": dp.id if dp else None,
                    "name": net.name, "metadata_port_id": None},
            "network_attrs": net_attrs,
            "network_tags": net_tags,
            "subnets": [],
            "apply": {"step": "skipped" if m.action == "skip" else "pending", "error": None},
            "rollback": {"step": None},
            "history": [],
        }
        meta_ports = [p for p in dst_ports if p.device_owner == DISTRIBUTED_OWNER]
        if meta_ports:
            entry["dst"]["metadata_port_id"] = meta_ports[0].id
        dst_by_cidr = {match_mod.norm_cidr(s.cidr): s for s in m.dst_subnets}
        for s in selected:
            ch = choices[s.id]
            sl = label(s.name, s.id)
            if s.ip_version == 6 and ch.ip is not None:
                issues.append(Issue("INFO", f"IPv6 bootstrap IP {ch.ip}: create with this safe singleton pool, "
                                    "initialize metadata then clear the pool", network=nl, subnet=sl))
            if ch.ip is None:
                issues.append(Issue("ERROR", f"no assignable address for metadata port in {s.cidr}", network=nl,
                                    subnet=sl))
            elif s.ip_version == 4 and ch.ip != ch.first:
                issues.append(Issue("WARN", f"metadata IP {ch.ip} is not {ch.first}: {ch.why_not_first}", network=nl,
                                    subnet=sl))
            sattrs, stags = attrs_mod.subnet_attrs(s, None, dp.id if dp else None, ch.ip or "", exts)
            se = {
                "src_id": s.id, "name": s.name, "cidr": match_mod.norm_cidr(s.cidr), "gateway_ip": s.gateway_ip,
                "enable_dhcp": s.enable_dhcp, "pools_src": list(s.allocation_pools or []),
                "metadata_ip": ch.ip if s.ip_version == 4 else None, "why_not_first": ch.why_not_first, "dst_id": None,
                "seed_ip": ch.ip if s.ip_version == 6 else None,
                "metadata_ip_actual": None, "dst_pools": None, "step": "pending",
                "attrs": sattrs, "tags": stags,
                "ip_version": s.ip_version,
            }
            ds = dst_by_cidr.get(match_mod.norm_cidr(s.cidr))
            if ds is not None:
                if s.ip_version == 6 and (ds.ipv6_address_mode != s.ipv6_address_mode or
                                          ds.ipv6_ra_mode != s.ipv6_ra_mode or ds.enable_dhcp != s.enable_dhcp):
                    issues.append(Issue("ERROR", "existing dest IPv6 subnet has different DHCP/RA modes",
                                        network=nl, subnet=sl))
                se["dst_id"] = ds.id
                se["dst_pools"] = list(ds.allocation_pools or [])
                actual = [f["ip_address"] for p in meta_ports for f in p.fixed_ips if f["subnet_id"] == ds.id]
                se["metadata_ip_actual"] = actual[0] if actual else None
                if m.action == "skip":  # D2: pre-existing dest network, no metadata/pool check
                    se["step"] = "existing"
                    if s.ip_version == 4:
                        issues.append(Issue("INFO", f"exists on dest: metadata {se['metadata_ip_actual'] or '-'}, "
                                                    f"pool [{pools_text(se['dst_pools'])}]; skipped",
                                            network=nl, subnet=sl))
                        clash = metadata_clash(ports, s, se["metadata_ip_actual"])
                        if clash:  # user decision 2026-12-18: a duplicate IP on the shared L2 stops the run
                            issues.append(Issue("ERROR", f"existing dest metadata IP conflicts with the source: {clash}; "
                                                         "fix the dest subnet/metadata port before syncing",
                                                network=nl, subnet=sl))
                        size = pool_size(se["dst_pools"])
                        if size > 1:
                            issues.append(Issue("WARN", f"existing dest pool has {size} addresses: dest may hand out "
                                                        "an address alive on the source L2; not changed (skipped)",
                                                network=nl, subnet=sl))
            entry["subnets"].append(se)
        if net.mtu:
            low = [d for d in physnet_nets if d.mtu and d.mtu < net.mtu and (m.dst is None or d.id != m.dst.id)
                   and d.network_type in ("vlan", "flat")]
            if low and m.action == "create":
                d = min(low, key=lambda x: x.mtu)
                issues.append(Issue("WARN", f"dest network {label(d.name, d.id)} on {dst_physnet} has mtu {d.mtu} < "
                                            f"source mtu {net.mtu}: dest may reject it", network=nl))
        entries.append(entry)

    issues.extend(quota_issues(dst_ops, entries, auto_quota=auto_quota))
    return entries, issues, extra_rows


def quota_needs(entries: list[dict]) -> dict[str, dict[str, int]]:
    """Outstanding resources per dest project, including a network creating at a crash boundary."""
    need: dict[str, dict[str, int]] = {}
    for e in entries:
        if e["action"] != "create" or not e["dst"]["project_id"]:
            continue
        n = need.setdefault(e["dst"]["project_id"], {"network": 0, "subnet": 0, "port": 0})
        if not e["dst"]["id"]:
            n["network"] += 1
            n["port"] += 1  # OVN metadata port
        n["subnet"] += sum(1 for se in e["subnets"] if not se["dst_id"])
    return need


def quota_issues(dst_ops, entries: list[dict], *, auto_quota: bool = False) -> list[Issue]:
    """P12: check dest quota and describe any requested automatic increase."""
    need = quota_needs(entries)
    out = []
    for pid, n in need.items():
        try:
            q = dst_ops.quota_details(pid)
        except Exception as exc:  # noqa: BLE001 - fail preflight without writes
            out.append(Issue("ERROR", f"cannot read dest quota of project {pid}: {exc}"))
            continue
        for res, count in n.items():
            d = q.get(res) or {}
            limit = d.get("limit")
            if not isinstance(limit, int):
                out.append(Issue("ERROR", f"cannot check dest quota {res} of project {pid}: missing or invalid limit"))
                continue
            if limit < 0:
                continue
            used, reserved = d.get("used"), d.get("reserved", 0)
            if any(not isinstance(v, int) or v < 0 for v in (used, reserved)):
                out.append(Issue("ERROR", f"cannot check dest quota {res} of project {pid}: invalid used/reserved"))
                continue
            if used + reserved + count > limit:
                required = used + reserved + count
                if auto_quota:
                    out.append(Issue("WARN", f"dest quota {res} of project {pid}: raise {limit} -> {required} "
                                             f"(--auto-quota; used {used} + reserved {reserved} + {count} to create)"))
                else:
                    out.append(Issue("ERROR", f"dest quota {res} of project {pid}: used {used} + reserved {reserved} + {count} to create > "
                                             f"limit {limit}; use --auto-quota to raise it"))
    return out
