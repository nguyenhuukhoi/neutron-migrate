"""Attributes copied from source to dest (DESIGN-NETSYNC §5)."""

from __future__ import annotations

from neutron_migrate.display import Issue, label
from neutron_migrate.netsync.match import marker


def network_attrs(net, dst_project_id: str, dst_physnet: str, exts: set[str],
                  issues: list[Issue] | None = None) -> tuple[dict, list[str]]:
    """Return (create_network kwargs, tags). Tags are never sent in the POST: kolla 2026.1 lists
    ``tag-creation`` but answers 400 "Attribute 'tags' not allowed in POST" (lab BUG-NS1), so the
    engine always PUTs them with set_tags right after the create."""
    nl = label(net.name, net.id)
    issues = issues if issues is not None else []
    attrs: dict = {
        "name": net.name,
        "provider_network_type": net.network_type,
        "provider_physical_network": dst_physnet,
        "is_shared": bool(net.shared),
        "is_router_external": bool(net.router_external),
        "is_admin_state_up": bool(net.admin_state_up),
        "description": net.description or "",
        "project_id": dst_project_id,
    }
    if net.network_type == "vlan":
        attrs["provider_segmentation_id"] = net.segmentation_id
    if net.mtu:
        attrs["mtu"] = int(net.mtu)
    if net.port_security_enabled is not None:
        attrs["is_port_security_enabled"] = bool(net.port_security_enabled)
    if net.vlan_transparent:
        attrs["is_vlan_transparent"] = True
    if net.dns_domain:
        if "dns-domain-ports" in exts:
            attrs["dns_domain"] = net.dns_domain
        else:
            issues.append(Issue("WARN", f"dns_domain {net.dns_domain} not copied: dest lacks dns-domain-ports",
                                network=nl))
    if net.qos_policy_id:
        issues.append(Issue("WARN", f"qos_policy_id {net.qos_policy_id} not copied", network=nl))
    tags = list(net.tags or []) + [marker(net.id)]
    return attrs, tags


IPV6_MODE_KEYS = ("ipv6_address_mode", "ipv6_ra_mode")


def create_subnet_body(attrs: dict) -> dict:
    """Drop unset IPv6 modes (journals written before this fix stored them as null)."""
    return {k: v for k, v in attrs.items() if not (k in IPV6_MODE_KEYS and v is None)}


def subnet_attrs(sub, dst_network_id: str | None, dst_project_id: str, metadata_ip: str,
                 exts: set[str]) -> tuple[dict, list[str]]:
    """IPv4 pool = metadata IP; IPv6 pool = empty. Preserve gateway and IPv6 modes."""
    attrs: dict = {
        "name": sub.name,
        "network_id": dst_network_id,
        "ip_version": sub.ip_version,
        "cidr": sub.cidr,
        "gateway_ip": sub.gateway_ip,
        "allocation_pools": [{"start": metadata_ip, "end": metadata_ip}],
        "dns_nameservers": list(sub.dns_nameservers or []),
        "host_routes": [dict(r) for r in (sub.host_routes or [])],
        "is_dhcp_enabled": bool(sub.enable_dhcp),
        "description": sub.description or "",
        "project_id": dst_project_id,
    }
    if sub.service_types:
        attrs["service_types"] = list(sub.service_types)
    if sub.ip_version == 6:
        attrs["allocation_pools"] = []
        # Neutron rejects an explicit null ("None is not in valid_values"): send a mode only when set.
        for key in IPV6_MODE_KEYS:
            if getattr(sub, key):
                attrs[key] = getattr(sub, key)
    tags = list(sub.tags or []) + [marker(sub.id)]
    return attrs, tags


def subnet_issues(sub, network_label: str) -> list[Issue]:
    out = []
    sl = label(sub.name, sub.id)
    if sub.ip_version == 6:
        modes = (None, "slaac", "dhcpv6-stateful", "dhcpv6-stateless")
        am, ra = sub.ipv6_address_mode, sub.ipv6_ra_mode
        if am not in modes or ra not in modes or (ra and ra != am) or (not sub.enable_dhcp and (am or ra)):
            out.append(Issue("ERROR", f"invalid IPv6 modes: address={am}, RA={ra}, DHCP={sub.enable_dhcp}",
                             network=network_label, subnet=sl))
        out.append(Issue("INFO", f"IPv6 mode={am or 'unset'}, RA={ra or 'unset'}: final allocation pool empty; "
                         "a metadata address may be retained after bootstrap",
                         network=network_label, subnet=sl))
        if am in ("slaac", "dhcpv6-stateless"):
            out.append(Issue("WARN", "IPv6 auto-addressing bypasses allocation pools: preserve VM MACs and check "
                             "address conflicts on the shared L2; an empty pool does not prevent SLAAC addresses",
                             network=network_label, subnet=sl))
        out.append(Issue("WARN", "IPv6 routers/RA are not migrated: retain or provide a compatible RA source on "
                         "the shared L2; avoid conflicting router advertisements", network=network_label, subnet=sl))
    if sub.segment_id:
        out.append(Issue("ERROR", f"routed subnet (segment_id {sub.segment_id}) not supported", network=network_label,
                         subnet=sl))
    if sub.subnetpool_id:
        out.append(Issue("WARN", f"subnetpool_id {sub.subnetpool_id} not copied (CIDR copied as is)",
                         network=network_label, subnet=sl))
    return out
