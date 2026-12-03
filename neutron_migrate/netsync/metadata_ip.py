"""Metadata IP ``X`` for each dest subnet (DESIGN-NETSYNC §7.2).

occupied = fixed IPs + allowed_address_pairs of every SOURCE port on the source network
         + fixed IPs + allowed_address_pairs of every DEST port on the dest network
           (except the OVN metadata port itself, which holds X once created)
         + gateway + --exclude
X = walk-up from network + 1 + skip_first (sorted runs + bisect).
"""

from __future__ import annotations

from dataclasses import dataclass

from neutron_migrate import ipplan

DISTRIBUTED_OWNER = "network:distributed"


@dataclass
class MetadataChoice:
    ip: str | None
    why_not_first: str
    first: str


def occupied(src_ports, src_subnets_v4, dst_ports, exclude) -> dict:
    occ = ipplan.build_occupied(src_ports, src_subnets_v4, exclude, cloud="SOURCE")
    dst = [p for p in dst_ports or [] if p.device_owner != DISTRIBUTED_OWNER]
    return ipplan.build_occupied(dst, src_subnets_v4, (), cloud="DEST", occ=occ)


def choose(occ: ipplan.Occupied, skip_first: int) -> MetadataChoice:
    x = ipplan.pick_up(occ, skip_first)
    first = int(occ.net.network_address) + 1 + skip_first
    return MetadataChoice(ip=ipplan.ip_str(x, occ.net.version) if x is not None else None,
                          why_not_first=ipplan.why_not_first(occ, x, skip_first),
                          first=ipplan.ip_str(first, occ.net.version))


def choose_all(src_ports, src_subnets_v4, dst_ports, exclude, skip_first: int,
               network_label: str = "-", issues: list | None = None) -> dict[str, MetadataChoice]:
    """X per subnet; an allowed_address_pair covering a whole subnet (SOURCE or DEST port)
    is appended to ``issues`` as ERROR (user decision 1B)."""
    occ = occupied(src_ports, src_subnets_v4, dst_ports, exclude)
    if issues is not None:
        issues.extend(ipplan.covering_issues(occ, {s.id: s for s in src_subnets_v4}, network_label))
    return {s.id: choose(occ[s.id], skip_first) for s in src_subnets_v4}
