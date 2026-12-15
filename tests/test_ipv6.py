"""Opt-in IPv6: address families, shared-L2 pools, lifecycle and mode detection."""

import ipaddress
import json

import pytest

from conftest import two_agent_network
from test_dhcpmove_resume_rollback import crash_once
from test_netsync import crash, src_net
from neutron_migrate import ipplan
from neutron_migrate.neutron_ops import Subnet


def add_v6(h, net, mode="dhcpv6-stateful", **kw):
    if not h.src.agents_:
        h.src.new_agent("net1")
    return h.src.add_subnet(net, "2001:db8:100::/64", name="sub-v6",
                            ipv6_address_mode=mode, ipv6_ra_mode=mode, **kw)


def dhcp_v6(h, mode="dhcpv6-stateful"):
    t = two_agent_network(h)
    sub = add_v6(h, t["net"], mode)
    for key, ip in (("p1", "2001:db8:100::2"), ("p2", "2001:db8:100::3")):
        t[key].fixed_ips.append({"subnet_id": sub.id, "ip_address": ip})
    return t, sub


def test_ipv6_ranges_skip_large_occupied_blocks_and_keep_families_separate():
    sub = Subnet(id="s", network_id="n", cidr="2001:db8::/64", ip_version=6)
    excluded = ipplan.parse_exclude(["2001:db8::8000:0:0:0/65"])
    occ = ipplan.build_occupied([], [sub], excluded)["s"]
    stats = ipplan.WalkStats()
    assert ipplan.ip_str(ipplan.pick(occ, stats=stats), 6) == "2001:db8::7fff:ffff:ffff:ffff"
    assert stats.iterations <= 2
    low = Subnet(id="low", network_id="n", cidr="::/120", ip_version=6)
    occ = ipplan.build_occupied([], [low], ipplan.parse_exclude(["0.0.0.0/24"]))["low"]
    assert ipplan.pick(occ) == 255
    assert ipplan.ip_str(ipplan.pick(occ), 6) == "::ff"
    assert ipplan.exclude_text(["::ff"]) == ["::ff"]
    with pytest.raises(ValueError, match="mixes address families"):
        ipplan.parse_exclude(["0.0.0.1-::ff"])
    assert ipplan.last_usable(ipaddress.ip_network("2001:db8::/128")) is None
    assert ipplan.last_usable(ipaddress.ip_network("2001:db8::/127")) == int(ipaddress.ip_address("2001:db8::1"))


def test_ipv6_dhcp_default_preserves_v6(h):
    t, sub = dhcp_v6(h)
    assert h.dhcp("--network", "net-a", "-y") == 0
    assert t["p1"].fixed_ips[1]["ip_address"] == "2001:db8:100::2"


def test_ipv6_only_dhcp_apply(h):
    t = two_agent_network(h, cidr="2001:db8:100::/64")
    t["sub"].ipv6_address_mode = "dhcpv6-stateful"
    t["sub"].ipv6_ra_mode = "dhcpv6-stateful"
    assert h.dhcp("--network", "net-a", "--include-ipv6", "-y") == 0
    assert t["p1"].fixed_ips[0]["ip_address"] == "2001:db8:100:0:ffff:ffff:ffff:ffff"


def test_ipv6_dhcp_apply_idempotent_verify_and_rollback(h, capsys):
    t, sub = dhcp_v6(h)
    h.src.add_port(t["net"], aap=["2001:db8:100:0:ffff:ffff:ffff:ffff"])
    args = ("--network", "net-a", "--include-ipv6", "--exclude", "2001:db8:100:0:ffff:ffff:ffff:fffe")
    assert h.dhcp(*args, "--dry-run") == 0
    assert "2001:db8:100:0:ffff:ffff:ffff:fffd" in capsys.readouterr().out
    assert not h.journals()
    assert h.dhcp(*args, "--verify-cmd", "check {ips}", "-y") == 0
    assert t["p1"].fixed_ips[1]["ip_address"] == "2001:db8:100:0:ffff:ffff:ffff:fffd"
    assert "2001:db8:100:0:ffff:ffff:ffff:fffd" in h.cmds[0][0]
    h.src.calls.clear()
    assert h.dhcp(*args, "-y") == 0
    assert not any(c[0] == "update_fixed_ips" for c in h.src.calls)
    assert h.dhcp("--rollback", h.journals()[0], "-y") == 0
    assert t["p1"].fixed_ips[1]["ip_address"] == "2001:db8:100::2"


@pytest.mark.parametrize("mode", ["slaac", "dhcpv6-stateless"])
def test_ipv6_dhcp_auto_addresses_preserved(h, capsys, mode):
    t, sub = dhcp_v6(h, mode)
    assert h.dhcp("--network", "net-a", "--include-ipv6", "-y") == 0
    assert "auto-addressed IPv6" in capsys.readouterr().out
    assert t["p1"].fixed_ips[1]["ip_address"] == "2001:db8:100::2"


def test_ipv6_dhcp_unknown_mode_blocks(h):
    dhcp_v6(h, None)
    assert h.dhcp("--network", "net-a", "--include-ipv6", "-y") == 3
    assert not any(c[0] == "update_fixed_ips" for c in h.src.calls)


def test_ipv6_dhcp_missing_agent_address_blocks(h):
    t, sub = dhcp_v6(h)
    t['p1'].fixed_ips = [f for f in t['p1'].fixed_ips if f['subnet_id'] != sub.id]
    assert h.dhcp('--network','net-a','--include-ipv6','-y') == 3
    assert not any(c[0] == 'update_fixed_ips' for c in h.src.calls)


def test_ipv6_dhcp_covering_aap_blocks_without_writes(h):
    t, sub = dhcp_v6(h)
    h.src.add_port(t["net"], aap=["::/0"])
    assert h.dhcp("--network", "net-a", "--include-ipv6", "-y") == 3
    assert not any(c[0] == "update_fixed_ips" for c in h.src.calls)


def test_old_ipv4_journal_without_flag_still_resumes(h):
    two_agent_network(h)
    crash_once(h.src, "remove_agent")
    assert h.dhcp("--network", "net-a", "-y") == 4
    path = h.journals()[0]
    data = h.journal()
    data["selection"].pop("include_ipv6")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    assert h.dhcp("--network", "net-a", "-y") == 0


def test_ipv6_dhcp_resume_requires_flag_and_replans_ipv6(h):
    t, sub = dhcp_v6(h)
    crash_once(h.src, "update_fixed_ips")
    assert h.dhcp("--network", "net-a", "--include-ipv6", "-y") == 4
    assert h.dhcp("--network", "net-a", "-y") == 3
    assert h.dhcp("--network", "net-a", "--include-ipv6", "-y") == 0
    assert t["p1"].fixed_ips[1]["ip_address"] == "2001:db8:100:0:ffff:ffff:ffff:ffff"


def test_ipv6_rollback_collision_is_preflight_error(h):
    t, sub = dhcp_v6(h)
    assert h.dhcp("--network", "net-a", "--include-ipv6", "-y") == 0
    h.src.add_port(t["net"], [(sub, "2001:db8:100::2")])
    h.src.calls.clear()
    assert h.dhcp("--rollback", h.journals()[0], "-y") == 3
    assert not any(c[0] == "update_fixed_ips" for c in h.src.calls)


@pytest.mark.parametrize("mode", ["dhcpv6-stateful", "dhcpv6-stateless", "slaac", None])
@pytest.mark.parametrize("dual_stack", [True, False])
def test_ipv6_sync_modes_empty_pool_and_rerun(h, capsys, mode, dual_stack):
    net = src_net(h)[0] if dual_stack else h.src.add_network("vlan100-net")
    add_v6(h, net, mode)
    args = ("--network", "vlan100-net", "--include-ipv6")
    assert h.sync(*args, "--dry-run") == 0
    output = capsys.readouterr().out
    assert f"IPv6 mode={mode or 'unset'}" in output
    assert not h.dst.subnets_ and not h.journals("net-sync")
    assert h.sync(*args, "-y") == 0
    dst = next(s for s in h.dst.subnets_.values() if s.ip_version == 6)
    assert dst.allocation_pools == []
    assert dst.ipv6_ra_mode == mode and dst.ipv6_address_mode == mode
    assert any(f["subnet_id"] == dst.id for p in h.dst.ports_.values() for f in p.fixed_ips)
    if dual_stack:
        assert len(h.dst.subnets_) == 2
    assert h.sync(*args, "-y") == 0
    assert "skip (match)" in capsys.readouterr().out
    assert h.sync("--rollback", h.journals("net-sync")[0], "-y") == 0
    assert not h.dst.networks_


def test_ipv6_sync_resume_and_selection_guard(h):
    net = h.src.add_network("v6")
    add_v6(h, net)
    crash(h.dst, "create_subnet")
    assert h.sync("--network", "v6", "--include-ipv6", "-y") == 4
    assert h.sync("--network", "v6", "-y") == 3
    assert h.sync("--network", "v6", "--include-ipv6", "-y") == 0
    assert len(h.dst.subnets_) == 1


@pytest.mark.parametrize("address_mode", ["slaac", "dhcpv6-stateless", "dhcpv6-stateful"])
def test_ipv6_sync_unset_ra_mode_is_omitted_not_null(h, capsys, address_mode):
    """RA from a physical router: source has an address mode but no ipv6_ra_mode.
    Neutron answers an explicit null with 400 'None is not in valid_values'."""
    net = h.src.add_network("v6")
    h.src.new_agent("net1")
    h.src.add_subnet(net, "2001:db8:100::/64", name="sub-v6", ipv6_address_mode=address_mode, ipv6_ra_mode=None)
    args = ("--network", "v6", "--include-ipv6")
    assert h.sync(*args, "--dry-run") == 0
    assert f"IPv6 mode={address_mode}, RA=unset" in capsys.readouterr().out
    assert h.sync(*args, "-y") == 0
    body = next(c[1] for c in h.dst.calls if c[0] == "create_subnet")
    assert "ipv6_ra_mode" not in body and body["ipv6_address_mode"] == address_mode
    dst = next(iter(h.dst.subnets_.values()))
    assert dst.ipv6_ra_mode is None and dst.ipv6_address_mode == address_mode
    assert h.sync(*args, "-y") == 0
    assert "skip (match)" in capsys.readouterr().out


def test_ipv6_sync_resumes_old_journal_with_null_modes(h):
    """A journal written before the fix stores the unset modes as null: the resumed create omits them."""
    net = h.src.add_network("v6")
    h.src.new_agent("net1")
    h.src.add_subnet(net, "2001:db8:100::/64", name="sub-v6", ipv6_address_mode="slaac", ipv6_ra_mode=None)
    crash(h.dst, "create_subnet", after=False)
    assert h.sync("--network", "v6", "--include-ipv6", "-y") == 4
    path = h.journals("net-sync")[0]
    data = json.load(open(path, encoding="utf-8"))
    se = data["networks"][0]["subnets"][0]
    assert "ipv6_ra_mode" not in se["attrs"]
    se["attrs"]["ipv6_ra_mode"] = None  # what the pre-fix planner wrote
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    assert h.sync("--network", "v6", "--include-ipv6", "-y") == 0
    dst = next(iter(h.dst.subnets_.values()))
    assert dst.ipv6_ra_mode is None and dst.ipv6_address_mode == "slaac"


@pytest.mark.parametrize('after', [True, False])
def test_ipv6_sync_resumes_bootstrap_pool_put(h, after):
    net=h.src.add_network('v6')
    add_v6(h,net)
    crash(h.dst,'update_subnet_pools',after=after)
    assert h.sync('--network','v6','--include-ipv6','-y') == 4
    assert h.sync('--network','v6','--include-ipv6','-y') == 0
    assert next(iter(h.dst.subnets_.values())).allocation_pools == []


@pytest.mark.parametrize("problem", ["mtu", "modes", "quota"])
def test_ipv6_sync_preflight_blocks_before_create(h, problem):
    net = h.src.add_network("v6", mtu=1200 if problem == "mtu" else 1500)
    sub = add_v6(h, net)
    if problem == "modes":
        sub.ipv6_ra_mode = "slaac"
    if problem == "quota":
        h.dst.quotas["p-admin"] = {r: {"limit": 0 if r == "subnet" else 100, "used": 0}
                                   for r in ("network", "subnet", "port")}
    assert h.sync("--network", "v6", "--include-ipv6", "-y") == 3
    assert not h.dst.networks_ and not h.journals("net-sync")


def test_ipv6_sync_existing_mode_mismatch_not_silently_skipped(h):
    net = h.src.add_network("v6")
    add_v6(h, net)
    dst = h.dst.add_network("v6")
    h.dst.add_subnet(dst, "2001:db8:100::/64", ipv6_address_mode="slaac", ipv6_ra_mode="slaac")
    assert h.sync("--network", "v6", "--include-ipv6", "--dry-run") == 3
