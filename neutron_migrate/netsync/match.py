"""Match a source network against the dest cloud (DESIGN-NETSYNC §4).

Key = (network_type, dest physnet, segmentation_id); flat -> (flat, physnet, None).
* no dest network with the key and no dest subnet with one of the CIDRs on the physnet -> create
* dest network with the key and the same IPv4 CIDR set -> skip (match)
* same key, other CIDRs -> ERROR (unless that network belongs to the journal being resumed)
* a source CIDR on another dest network of the physnet -> ERROR
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field

from neutron_migrate.display import Issue, label
from neutron_migrate.neutron_ops import Network

SUPPORTED_TYPES = ("vlan",)
TAG_PREFIX = "netsync:src="
# Rollback limits its search for a network created just before a crash.
ADOPT_SKEW_SECONDS = 120


def adopt_hint(src_network_id: str, dst_network_id: str) -> str:
    return (f"only if you verified this exact network belongs to the interrupted run: "
            f"openstack network set --tag {marker(src_network_id)} {dst_network_id} and rerun; "
            "otherwise leave it unchanged and resolve the VLAN conflict")


def marker(src_network_id: str) -> str:
    return f"{TAG_PREFIX}{src_network_id}"


def norm_cidr(cidr: str) -> str:
    return str(ipaddress.ip_network(cidr, strict=False))


def vlan_text(net: Network) -> str:
    if net.network_type == "flat":
        return "flat"
    return str(net.segmentation_id) if net.segmentation_id is not None else "-"


def vlan_text_from(entry: dict) -> str:
    """VLAN column for a journal network entry."""
    src = entry["src"]
    if src.get("type") == "flat":
        return "flat"
    return str(src.get("vlan")) if src.get("vlan") is not None else "-"


def not_vlan(net: Network) -> bool:
    """net-sync handles VLAN provider networks only (user decision 2026-12-18): any other visible
    type (vxlan, geneve, gre, flat, local) is skipped with a WARN instead of stopping the run.
    Hidden provider attributes (non-admin) are not 'not vlan': source_issues reports them."""
    return net.network_type is not None and net.network_type not in SUPPORTED_TYPES


def source_issues(net: Network, dst_physnet: str) -> list[Issue]:
    """P4: vlan, single segment, has a segmentation id."""
    out = []
    nl = label(net.name, net.id)
    if net.network_type is None and net.physical_network is None and net.segmentation_id is None:
        # Neutron hides provider:* from non-admin users (returns null, no 403) -- lab OBS-NS5
        out.append(Issue("ERROR", "admin credentials required on the source cloud (provider attributes hidden by "
                                  "policy)", network=nl))
        return out
    if net.segments and len(net.segments) > 1:
        out.append(Issue("ERROR", f"source network has {len(net.segments)} segments (multi-segment not supported)",
                         network=nl))
        return out
    if net.network_type not in SUPPORTED_TYPES:
        out.append(Issue("ERROR", f"source network type {net.network_type} not supported (only vlan)",
                         network=nl))
        return out
    if net.network_type == "vlan" and net.segmentation_id is None:
        out.append(Issue("ERROR", "source vlan network has no segmentation_id", network=nl))
    if net.physical_network and net.physical_network != dst_physnet:
        out.append(Issue("WARN", f"source physnet {net.physical_network} != dest physnet {dst_physnet}; make sure "
                                 "they are the same L2", network=nl))
    return out


@dataclass
class MatchResult:
    action: str  # create | skip | resume | error
    dst: Network | None = None
    dst_subnets: list = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)


def dest_candidates(dst_ops, net: Network, dst_physnet: str) -> list[Network]:
    q = {"provider_network_type": net.network_type, "provider_physical_network": dst_physnet}
    if net.network_type == "vlan":
        q["provider_segmentation_id"] = net.segmentation_id
    return dst_ops.networks(**q)


def owned_by_journal(d: Network, net: Network, journal_entry: dict | None) -> bool:
    if journal_entry is None:
        return False
    if journal_entry.get("dst", {}).get("id") == d.id:
        return True
    if marker(net.id) in (d.tags or []):
        return True
    return False


def match(dst_ops, net: Network, src_cidrs: list[str], dst_physnet: str,
          journal_entry: dict | None = None, journal_created_ts: float | None = None,
          include_ipv6: bool = False, expected_project_id: str | None = None) -> MatchResult:
    nl = label(net.name, net.id)
    want = sorted(norm_cidr(c) for c in src_cidrs)
    res = MatchResult(action="create")
    cands = dest_candidates(dst_ops, net, dst_physnet)
    if cands:
        d = cands[0]
        subs = [s for s in dst_ops.subnets_of(d.id)]
        have = sorted(norm_cidr(s.cidr) for s in subs if s.ip_version == 4 or include_ipv6)
        res.dst, res.dst_subnets = d, subs
        if owned_by_journal(d, net, journal_entry):
            res.action = "resume"
        elif have == want:
            res.action = "skip"
            if d.name != net.name:
                res.issues.append(Issue("WARN", f"dest network with the same VLAN is named '{d.name}' ({d.id})",
                                        network=nl))
        else:
            res.action = "error"
            hint = ""
            if journal_entry is not None and journal_entry.get("apply", {}).get("step") == "network_creating":
                hint = "; " + adopt_hint(net.id, d.id)
            res.issues.append(Issue("ERROR", f"vlan {vlan_text(net)} exists on dest as {label(d.name, d.id)} ({d.id}) "
                                             f"with CIDRs [{', '.join(have)}]; source has [{', '.join(want)}]{hint}",
                                    network=nl))
        if expected_project_id and d.project_id != expected_project_id:
            res.action = "error"
            res.issues.append(Issue("ERROR", f"dest network {d.id} belongs to project {d.project_id}, "
                                    f"expected mapped project {expected_project_id}", network=nl))
    for cidr in want:
        for s in dst_ops.subnets(cidr=cidr):
            if res.dst is not None and s.network_id == res.dst.id:
                continue
            other = dst_ops.get_network(s.network_id)
            if other is None or other.physical_network != dst_physnet:
                continue
            res.action = "error"
            res.issues.append(Issue("ERROR", f"cidr {cidr} exists on dest in {label(other.name, other.id)} "
                                             f"(vlan {vlan_text(other)}) but source vlan is {vlan_text(net)}",
                                    network=nl))
    return res
