"""Family-aware address planning: DHCP relocation and IPv4 metadata allocation.

``Occupied`` holds, per subnet, single addresses (``points``: int -> record) and big
ranges (``ranges``: (lo, hi, record)). Both walks run over merged runs with bisect,
so the cost depends on the number of occupied runs, never on the CIDR size.

Record kinds: port, aap, aap-range, gateway, exclude, dhcp-plan.
"""

from __future__ import annotations

import bisect
import ipaddress
from dataclasses import dataclass, field
from typing import Iterable, Sequence

AAP_ENUM_LIMIT = 256


def ip_int(ip: str) -> int:
    return int(ipaddress.ip_address(ip))


def ip_str(value: int, version: int = 4) -> str:
    return str((ipaddress.IPv6Address if version == 6 else ipaddress.IPv4Address)(value))


def as_net(cidr: str) -> ipaddress.IPv4Network | ipaddress.IPv6Network:
    return ipaddress.ip_network(cidr, strict=False)


# --------------------------------------------------------------------- boundaries
def last_usable(net) -> int | None:
    """Highest address Neutron accepts for a fixed IP (ipam/utils.py check_subnet_ip).

    IPv4: broadcast - 1, /31: last, /32: None. IPv6: last, /128: None.
    """
    if net.version == 6:
        return int(net[-1]) if net.prefixlen < 128 else None
    if net.prefixlen <= 30:
        return int(net.broadcast_address) - 1
    if net.prefixlen == 31:
        return int(net[-1])
    return None


def first_usable(net) -> int:
    """network + 1 for every prefixlen (conservative, L5)."""
    return int(net.network_address) + 1


# --------------------------------------------------------------------- --exclude
def parse_exclude(values: Iterable[str] | None) -> list[tuple[int, int, int]]:
    """Parse IP/CIDR/range as (version, low, high), keeping address families distinct."""
    out = []
    for raw in values or []:
        v = raw.strip()
        if not v:
            raise ValueError("empty --exclude value")
        try:
            if "-" in v:
                a, b = (x.strip() for x in v.split("-", 1))
                lo, hi = ipaddress.ip_address(a), ipaddress.ip_address(b)
                if lo.version != hi.version:
                    raise ValueError(f"--exclude range mixes address families: {raw}")
                if int(lo) > int(hi):
                    raise ValueError(f"--exclude range start > end: {raw}")
                out.append((lo.version, int(lo), int(hi)))
            elif "/" in v:
                n = ipaddress.ip_network(v, strict=False)
                out.append((n.version, int(n.network_address), int(n.broadcast_address)))
            else:
                a = ipaddress.ip_address(v)
                out.append((a.version, int(a), int(a)))
        except ipaddress.AddressValueError as exc:
            raise ValueError(f"invalid --exclude {raw!r}: {exc}") from None
        except ipaddress.NetmaskValueError as exc:
            raise ValueError(f"invalid --exclude {raw!r}: {exc}") from None
    return out


def exclude_text(values: Iterable[str] | None) -> list[str]:
    """Normalized, sorted --exclude list for journal selections."""
    items = []
    for version, lo, hi in parse_exclude(values):
        items.append(ip_str(lo, version) if lo == hi else f"{ip_str(lo, version)}-{ip_str(hi, version)}")
    return sorted(set(items))


# --------------------------------------------------------------------- occupied
@dataclass
class Occupied:
    net: object
    points: dict[int, dict] = field(default_factory=dict)
    claims: dict[int, list[dict]] = field(default_factory=dict)
    ranges: list[tuple[int, int, dict]] = field(default_factory=list)
    # allowed_address_pairs whose CIDR contains the whole subnet (e.g. 0.0.0.0/0): preflight ERROR
    covering: list[dict] = field(default_factory=list)

    def add(self, ip: int, rec: dict) -> None:
        self.points.setdefault(ip, rec)
        self.claims.setdefault(ip, []).append(rec)

    def add_range(self, lo: int, hi: int, rec: dict) -> None:
        self.ranges.append((lo, hi, rec))

    def record_for(self, ip: int) -> dict | None:
        rec = self.points.get(ip)
        if rec is not None:
            return rec
        for lo, hi, r in self.ranges:
            if lo <= ip <= hi:
                return r
        return None

    def __contains__(self, ip: int) -> bool:
        return self.record_for(ip) is not None

    def self_eligible(self, ip: int, port_id: str) -> bool:
        """The current address may be kept only when this port is its sole claimant."""
        claims = self.claims.get(ip, [])
        if not claims or any(r.get("kind") != "port" or r.get("port_id") != port_id for r in claims):
            return False
        return not any(lo <= ip <= hi for lo, hi, _ in self.ranges)


def _port_rec(kind: str, port, cloud: str | None, **extra) -> dict:
    rec = {
        "kind": kind,
        "port_id": port.id,
        "port_name": port.name or "",
        "device_owner": port.device_owner or "",
    }
    if cloud:
        rec["cloud"] = cloud
    rec.update(extra)
    return rec


def build_occupied(ports: Sequence, subnets: Sequence, exclude: Sequence[tuple[int, int, int]] = (),
                   cloud: str | None = None, occ: dict | None = None) -> dict[str, Occupied]:
    """subnet_id -> Occupied for the supplied IPv4/IPv6 subnets.

    A fixed IP is attributed to its subnet_id when known, otherwise to the subnet whose
    CIDR contains it (used by net-sync to merge DEST ports into SOURCE subnets).
    allowed_address_pairs: host IP or CIDR, clipped to each subnet; CIDRs with at most
    256 addresses are enumerated, bigger ones become one range. A pair whose CIDR
    contains the whole subnet (e.g. 0.0.0.0/0) is recorded in ``covering`` instead:
    callers turn it into a preflight ERROR (see covering_issues).
    """
    occ = {} if occ is None else occ
    nets = {}
    for s in subnets:
        n = as_net(s.cidr)
        nets[s.id] = n
        occ.setdefault(s.id, Occupied(net=n))

    def owner_of(ip_obj, subnet_id=None):
        if subnet_id in nets and ip_obj in nets[subnet_id]:
            return subnet_id
        for sid, n in nets.items():
            if ip_obj in n:
                return sid
        return None

    for p in ports:
        for f in p.fixed_ips or []:
            try:
                ip_obj = ipaddress.ip_address(f["ip_address"])
            except (KeyError, ValueError):
                continue
            sid = owner_of(ip_obj, f.get("subnet_id"))
            if sid:
                occ[sid].add(int(ip_obj), _port_rec("port", p, cloud))
        for pair in p.allowed_address_pairs or []:
            try:
                target = ipaddress.ip_network(pair["ip_address"], strict=False)
            except (KeyError, ValueError):
                continue
            is_host = target.num_addresses == 1
            for sid, n in nets.items():
                if target.version != n.version or not target.overlaps(n):
                    continue
                if not is_host and target.prefixlen <= n.prefixlen and n.subnet_of(target):
                    occ[sid].covering.append(_port_rec("aap-cover", p, cloud, cidr=str(target)))
                    continue
                lo = max(int(target.network_address), int(n.network_address))
                hi = min(int(target.broadcast_address), int(n.broadcast_address))
                if is_host:
                    occ[sid].add(lo, _port_rec("aap", p, cloud))
                elif target.num_addresses <= AAP_ENUM_LIMIT:
                    for ip in range(lo, hi + 1):
                        occ[sid].add(ip, _port_rec("aap", p, cloud, cidr=str(target)))
                else:
                    occ[sid].add_range(lo, hi, _port_rec("aap-range", p, cloud, cidr=str(target)))
    for s in subnets:
        if s.id not in nets:
            continue
        if s.gateway_ip:
            try:
                g = ipaddress.ip_address(s.gateway_ip)
            except ValueError:
                g = None
            if g is not None and g.version == nets[s.id].version:
                occ[s.id].add(int(g), {"kind": "gateway"})
        n = nets[s.id]
        for version, lo, hi in exclude:
            if version != n.version:
                continue
            a = max(lo, int(n.network_address))
            b = min(hi, int(n.broadcast_address))
            if a > b:
                continue
            if b - a < AAP_ENUM_LIMIT:
                for ip in range(a, b + 1):
                    occ[s.id].add(ip, {"kind": "exclude"})
            else:
                occ[s.id].add_range(a, b, {"kind": "exclude"})
    return occ


def covering_issues(occ: dict, subnets: dict, network_label: str) -> list:
    """ERROR issues for allowed_address_pairs covering a whole subnet (user decision 1B)."""
    from neutron_migrate.display import Issue, label, name_and_id

    out = []
    for sid, o in occ.items():
        sub = subnets.get(sid)
        if sub is None:
            continue
        for rec in o.covering:
            cloud = f"{rec['cloud']} " if rec.get("cloud") else ""
            port = name_and_id(rec.get("port_name"), rec.get("port_id"))
            out.append(Issue(
                "ERROR",
                f"{cloud}port {port} ({rec.get('device_owner') or '-'}): AAP {rec['cidr']} covers the whole subnet "
                f"{sub.cidr}; change the port's allowed_address_pairs to specific IPs and rerun",
                network=network_label, subnet=label(sub.name, sub.id), port=port))
    return out


def merge_runs(occ: Occupied) -> list[tuple[int, int]]:
    """Sorted, merged (lo, hi) runs of every occupied address/range."""
    spans = [(ip, ip) for ip in occ.points] + [(lo, hi) for lo, hi, _ in occ.ranges]
    spans.sort()
    runs: list[list[int]] = []
    for lo, hi in spans:
        if runs and lo <= runs[-1][1] + 1:
            if hi > runs[-1][1]:
                runs[-1][1] = hi
        else:
            runs.append([lo, hi])
    return [(a, b) for a, b in runs]


def _run_containing(runs: list[tuple[int, int]], starts: list[int], c: int) -> tuple[int, int] | None:
    i = bisect.bisect_right(starts, c) - 1
    if i >= 0 and runs[i][0] <= c <= runs[i][1]:
        return runs[i]
    return None


class WalkStats:
    """Counts loop iterations (unit tests check iterations <= number of runs + 1)."""

    def __init__(self) -> None:
        self.iterations = 0


def pick(occ: Occupied, self_ip: int | None = None, stats: WalkStats | None = None,
         runs: list[tuple[int, int]] | None = None, self_port_id: str | None = None) -> int | None:
    """Walk-down: highest assignable address, idempotent for ``self_ip`` (D1, D3).

    ``self_ip`` (the port's own current address) is kept when every address above it is
    occupied, so a second run never moves a port that already sits at its best address.
    """
    net = occ.net
    top = last_usable(net)
    if top is None:
        return None
    bottom = first_usable(net)
    runs = merge_runs(occ) if runs is None else runs
    starts = [r[0] for r in runs]
    c = top
    while c >= bottom:
        if stats is not None:
            stats.iterations += 1
        if c == self_ip and (self_port_id is None or occ.self_eligible(c, self_port_id)):
            return c
        run = _run_containing(runs, starts, c)
        if run is None:
            return c
        if self_ip is not None and run[0] <= self_ip <= c and (
                self_port_id is None or occ.self_eligible(self_ip, self_port_id)):
            return self_ip
        c = run[0] - 1
    return None


def pick_up(occ: Occupied, skip_first: int, stats: WalkStats | None = None,
            runs: list[tuple[int, int]] | None = None) -> int | None:
    """Walk-up from network + 1 + skip_first to the first assignable address (net-sync S6)."""
    net = occ.net
    top = last_usable(net)
    if top is None:
        return None
    c = max(int(net.network_address) + 1 + skip_first, first_usable(net))
    runs = merge_runs(occ) if runs is None else runs
    starts = [r[0] for r in runs]
    while c <= top:
        if stats is not None:
            stats.iterations += 1
        run = _run_containing(runs, starts, c)
        if run is None:
            return c
        c = run[1] + 1
    return None


# --------------------------------------------------------------------- explanations
def _who(rec: dict) -> str:
    return rec.get("port_name") or rec.get("port_id") or "?"


def explain(ip: int, rec: dict | None, version: int = 4) -> str:
    """'<ip>: <why>' for an occupied address (DESIGN-V2 §5.3, DESIGN-NETSYNC §7.2)."""
    s = ip_str(ip, version)
    if rec is None:
        return f"{s}: not assignable"
    kind = rec.get("kind")
    cloud = f"{rec['cloud']} " if rec.get("cloud") else ""
    if kind == "port":
        return f"{s}: used by {cloud}port {_who(rec)} ({rec.get('device_owner') or '-'})"
    if kind == "aap":
        if rec.get("cidr"):
            return f"{s}: inside allowed_address_pair {rec['cidr']} of {cloud}port {_who(rec)}"
        return f"{s}: allowed_address_pair of {cloud}port {_who(rec)}"
    if kind == "aap-range":
        return f"{s}: inside allowed_address_pair {rec.get('cidr')} of {cloud}port {_who(rec)}"
    if kind == "gateway":
        return f"{s}: gateway"
    if kind == "dhcp-plan":
        return f"{s}: taken by DHCP port {_who(rec)} in this plan"
    if kind == "exclude":
        return f"{s}: excluded by --exclude"
    return f"{s}: {kind}"


def why_not_last(occ: Occupied, target: int | None) -> str:
    last = last_usable(occ.net)
    if last is None:
        return "-"
    if target == last:
        return "-"
    return explain(last, occ.record_for(last), occ.net.version)


def why_not_first(occ: Occupied, target: int | None, skip_first: int) -> str:
    first = int(occ.net.network_address) + 1 + skip_first
    if target == first:
        return "-"
    rec = occ.record_for(first)
    if rec is None:
        last = last_usable(occ.net)
        if last is None or first > last:
            return f"{ip_str(first, occ.net.version)}: outside usable range"
    return explain(first, rec, occ.net.version)


def last_occupant(occ: Occupied) -> dict | None:
    last = last_usable(occ.net)
    if last is None:
        return None
    rec = occ.record_for(last)
    if rec is None:
        return None
    return {"ip": ip_str(last, occ.net.version), **rec}
