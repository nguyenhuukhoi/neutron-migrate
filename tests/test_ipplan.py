"""ipplan: boundaries, walk-down, explanations (DESIGN-V2 §5)."""

import ipaddress
import time
from types import SimpleNamespace as NS

import pytest

from neutron_migrate import ipplan

NET = ipaddress.ip_network("10.0.0.0/24")


def port(pid, ips, name="", owner="compute:nova", aap=()):
    return NS(id=pid, name=name, device_owner=owner,
              fixed_ips=[{"subnet_id": "s1", "ip_address": ip} for ip in ips],
              allowed_address_pairs=[{"ip_address": a} for a in aap])


def subnet(cidr="10.0.0.0/24", gw="10.0.0.1", sid="s1"):
    return NS(id=sid, cidr=cidr, gateway_ip=gw)


def occ_for(ports, sub=None, exclude=()):
    sub = sub or subnet()
    return ipplan.build_occupied(ports, [sub], list(exclude))[sub.id]


def ip(i):
    return ipplan.ip_str(i)


def test_last_usable_v4_24_is_254():
    assert ip(ipplan.last_usable(NET)) == "10.0.0.254"
    assert ip(ipplan.first_usable(NET)) == "10.0.0.1"


def test_last_usable_v4_31_is_last():
    n = ipaddress.ip_network("10.0.0.0/31")
    assert ip(ipplan.last_usable(n)) == "10.0.0.1"
    assert ip(ipplan.first_usable(n)) == "10.0.0.1"  # never the network address (L5)


def test_last_usable_v4_32_none():
    assert ipplan.last_usable(ipaddress.ip_network("10.0.0.5/32")) is None
    o = occ_for([], subnet("10.0.0.5/32", None))
    assert ipplan.pick(o) is None


def test_pick_skips_vm_port_and_explains():
    o = occ_for([port("vm-uuid", ["10.0.0.254"], name="vm-web-01")])
    t = ipplan.pick(o, self_ip=ipplan.ip_int("10.0.0.2"))
    assert ip(t) == "10.0.0.253"
    assert ipplan.why_not_last(o, t) == "10.0.0.254: used by port vm-web-01 (compute:nova)"
    # nameless port -> full UUID
    o2 = occ_for([port("6f1c2a30-1111-4e2b-9c0d-aaaaaaaaaaaa", ["10.0.0.254"])])
    assert ipplan.why_not_last(o2, ipplan.pick(o2)) == (
        "10.0.0.254: used by port 6f1c2a30-1111-4e2b-9c0d-aaaaaaaaaaaa (compute:nova)")


def test_pick_skips_aap_ip_and_cidr_range():
    o = occ_for([port("lb", ["10.0.0.10"], name="lb-a", aap=["10.0.0.254"])])
    t = ipplan.pick(o)
    assert ip(t) == "10.0.0.253"
    assert ipplan.why_not_last(o, t) == "10.0.0.254: allowed_address_pair of port lb-a"
    # small CIDR pair (enumerated)
    o = occ_for([port("lb", ["10.0.0.10"], name="lb-b", aap=["10.0.0.248/29"])])
    t = ipplan.pick(o)
    assert ip(t) == "10.0.0.247"
    assert ipplan.why_not_last(o, t) == "10.0.0.254: inside allowed_address_pair 10.0.0.248/29 of port lb-b"
    # pair bigger than 256 addresses but smaller than the subnet -> one occupied range
    big = subnet("10.0.0.0/16", "10.0.0.1")
    o = occ_for([port("lb", ["10.0.0.10"], name="lb-c", aap=["10.0.252.0/22"])], big)
    assert o.ranges and not o.covering
    t = ipplan.pick(o)
    assert ip(t) == "10.0.251.255"
    assert ipplan.why_not_last(o, t) == "10.0.255.254: inside allowed_address_pair 10.0.252.0/22 of port lb-c"
    # pair covering the whole subnet (0.0.0.0/0, the subnet itself, a supernet) -> 'covering', not a range
    for cidr in ("0.0.0.0/0", "10.0.0.0/24", "10.0.0.0/8"):
        o = occ_for([port("fw", ["10.0.0.10"], name="fw", aap=[cidr])])
        assert [r["cidr"] for r in o.covering] == [cidr] and not o.ranges
    # pairs of other subnets / IPv6 are ignored
    o = occ_for([port("x", ["10.0.0.10"], aap=["10.9.0.254", "2001:db8::1"])])
    assert ip(ipplan.pick(o)) == "10.0.0.254"


def test_pick_skips_gateway():
    o = occ_for([], subnet(gw="10.0.0.254"))
    t = ipplan.pick(o)
    assert ip(t) == "10.0.0.253"
    assert ipplan.why_not_last(o, t) == "10.0.0.254: gateway"


def test_pick_skips_exclude_range():
    excl = ipplan.parse_exclude(["10.0.0.250-10.0.0.254", "10.0.0.240/30", "10.0.0.249"])
    o = occ_for([], exclude=excl)
    t = ipplan.pick(o)
    assert ip(t) == "10.0.0.248"
    assert ipplan.why_not_last(o, t) == "10.0.0.254: excluded by --exclude"
    with pytest.raises(ValueError):
        ipplan.parse_exclude(["10.0.0.9-10.0.0.1"])
    with pytest.raises(ValueError):
        ipplan.parse_exclude(["bogus"])
    assert ipplan.exclude_text(["10.0.0.5", "10.0.0.0/30"]) == ["10.0.0.0-10.0.0.3", "10.0.0.5"]


def test_pick_reserves_for_other_dhcp_port_in_plan():
    o = occ_for([port("d1", ["10.0.0.2"], owner="network:dhcp"), port("d2", ["10.0.0.3"], owner="network:dhcp")])
    t1 = ipplan.pick(o, self_ip=ipplan.ip_int("10.0.0.2"))
    o.add(t1, {"kind": "dhcp-plan", "port_id": "d1", "port_name": "dhcp-01"})
    t2 = ipplan.pick(o, self_ip=ipplan.ip_int("10.0.0.3"))
    assert (ip(t1), ip(t2)) == ("10.0.0.254", "10.0.0.253")
    assert ipplan.why_not_last(o, t2) == "10.0.0.254: taken by DHCP port dhcp-01 in this plan"


def test_pick_idempotent_self_ip():
    # ports already at .254/.253: both stay (no ping-pong, H1)
    o = occ_for([port("d1", ["10.0.0.254"], owner="network:dhcp"), port("d2", ["10.0.0.253"], owner="network:dhcp")])
    assert ip(ipplan.pick(o, self_ip=ipplan.ip_int("10.0.0.254"))) == "10.0.0.254"
    assert ip(ipplan.pick(o, self_ip=ipplan.ip_int("10.0.0.253"))) == "10.0.0.253"
    assert ipplan.why_not_last(o, ipplan.ip_int("10.0.0.254")) == "-"
    # self inside a longer occupied run below the top: kept, never moved lower
    o = occ_for([port("vm", ["10.0.0.254", "10.0.0.253"]), port("d", ["10.0.0.252"], owner="network:dhcp"),
                 port("vm2", ["10.0.0.251"])])
    assert ip(ipplan.pick(o, self_ip=ipplan.ip_int("10.0.0.252"))) == "10.0.0.252"


def test_pick_does_not_keep_excluded_or_claimed_self_ip():
    own = port("d", ["10.0.0.254"], owner="network:dhcp")
    excluded = occ_for([own], exclude=ipplan.parse_exclude(["10.0.0.254"]))
    assert ip(ipplan.pick(excluded, self_ip=ipplan.ip_int("10.0.0.254"), self_port_id="d")) == "10.0.0.253"
    claimed = occ_for([own, port("vm", [], aap=["10.0.0.254/32"])])
    assert ip(ipplan.pick(claimed, self_ip=ipplan.ip_int("10.0.0.254"), self_port_id="d")) == "10.0.0.253"


def test_walkdown_runs_not_addresses():
    n = ipaddress.ip_network("10.0.0.0/8")
    o = ipplan.Occupied(net=n)
    top = ipplan.last_usable(n)
    for k in range(2 ** 20):
        o.points[top - k] = {"kind": "port", "port_id": "x", "port_name": "", "device_owner": "compute:nova"}
    runs = ipplan.merge_runs(o)  # built once per subnet (O(n log n))
    stats = ipplan.WalkStats()
    t0 = time.perf_counter()
    t = ipplan.pick(o, stats=stats, runs=runs)
    elapsed = time.perf_counter() - t0
    assert t == top - 2 ** 20
    assert elapsed < 0.1
    assert stats.iterations <= len(runs) + 1
    # walk-up uses the same run skipping
    o2 = ipplan.Occupied(net=n)
    start = int(n.network_address) + 4
    for k in range(2 ** 20):
        o2.points[start + k] = {"kind": "port"}
    runs2 = ipplan.merge_runs(o2)
    stats2 = ipplan.WalkStats()
    t0 = time.perf_counter()
    assert ipplan.pick_up(o2, 3, stats=stats2, runs=runs2) == start + 2 ** 20
    assert time.perf_counter() - t0 < 0.1
    assert stats2.iterations <= len(runs2) + 1


def test_aap_covering_whole_subnet_is_error_issue():
    o = ipplan.build_occupied([port("6f1c2a30-1111-4e2b-9c0d-aaaaaaaaaaaa", ["10.0.0.10"], name="fw",
                                    owner="compute:nova", aap=["0.0.0.0/0"])], [subnet()], [])
    sub = NS(id="s1", cidr="10.0.0.0/24", name="sub-a")
    issues = ipplan.covering_issues(o, {"s1": sub}, "net-a")
    assert len(issues) == 1 and issues[0].is_error
    assert issues[0].reason == ("port fw (6f1c2a30-1111-4e2b-9c0d-aaaaaaaaaaaa) (compute:nova): AAP 0.0.0.0/0 covers "
                                "the whole subnet 10.0.0.0/24; change the port's allowed_address_pairs to specific "
                                "IPs and rerun")
    assert (issues[0].network, issues[0].subnet) == ("net-a", "sub-a")
