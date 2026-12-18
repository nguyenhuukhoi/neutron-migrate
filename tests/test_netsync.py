"""net-sync: match, mapping, attrs, metadata IP, preflight, apply/resume/rollback, display."""

import ipaddress
import json
from types import SimpleNamespace as NS

import pytest
from conftest import DST_PASSWORD, SRC_PASSWORD, two_agent_network
from fake_cloud import FakeCloud
from openstack import exceptions

from neutron_migrate import ipplan
from neutron_migrate.netsync import metadata_ip
from neutron_migrate.netsync.match import marker


def src_net(h, name="vlan100-net", cidr="10.100.0.0/24", segid=100, relocated=True, **kw):
    """Source network with 2 DHCP-agent ports (relocated to the top unless told otherwise)."""
    c = h.src
    a1 = next((a for a in c.agents_.values() if a.host == "net1"), None) or c.new_agent("net1")
    a2 = next((a for a in c.agents_.values() if a.host == "net2"), None) or c.new_agent("net2")
    net = c.add_network(name, segid=segid, **kw)
    n = ipaddress.ip_network(cidr)
    end = n[200] if n.num_addresses > 201 else n.broadcast_address - 1
    sub = c.add_subnet(net, cidr, name=f"sub-{name}", pools=[{"start": str(n[2]), "end": str(end)}])
    ips = (n.broadcast_address - 1, n.broadcast_address - 2) if relocated else (n.network_address + 2,
                                                                               n.network_address + 3)
    c.add_dhcp_port(net, a1, [(sub, str(ips[0]))])
    c.add_dhcp_port(net, a2, [(sub, str(ips[1]))])
    return net, sub


def dst_networks(h, physnet="physnet1"):
    return [n for n in h.dst.networks_.values() if n.physical_network == physnet]


def d_id(h):
    return dst_networks(h)[0].id


def created_calls(h, name):
    return [c for c in h.dst.calls if c[0] == name]


def dest_meta(h, network, subnet, ip):
    meta = next(p for p in h.dst.ports_.values() if p.network_id == network.id)
    meta.fixed_ips.append({"subnet_id": subnet.id, "ip_address": ip})


# --------------------------------------------------------------------------- match (S2, S10)
def test_match_skip_when_vlan_and_cidrs_equal(h, capsys):
    src_net(h)
    d = h.dst.add_network("other-name", segid=100)
    ds = h.dst.add_subnet(d, "10.100.0.0/24", pools=[{"start": "10.100.0.4", "end": "10.100.0.4"}])
    dest_meta(h, d, ds, "10.100.0.4")
    assert h.sync("--network", "vlan100-net", "-y") == 0
    out = capsys.readouterr().out
    assert "skip (match)" in out and "Nothing to create" in out
    assert "is named 'other-name'" in out
    assert not created_calls(h, "create_network")
    assert not h.journals("net-sync")


def test_match_error_vlan_same_cidr_differs(h, capsys):
    src_net(h)
    d = h.dst.add_network("vlan100-dst", segid=100)
    h.dst.add_subnet(d, "10.200.0.0/24")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    out = capsys.readouterr().out
    assert f"vlan 100 exists on dest as vlan100-dst ({d.id}) with CIDRs [10.200.0.0/24]; source has [10.100.0.0/24]" in out


def test_match_refuses_network_in_wrong_dest_project(h, capsys):
    src_net(h)
    h.dst.add_project("other-project", "other")
    d = h.dst.add_network("vlan100-net", segid=100, project_id="other-project")
    ds = h.dst.add_subnet(d, "10.100.0.0/24", pools=[{"start": "10.100.0.4", "end": "10.100.0.4"}])
    dest_meta(h, d, ds, "10.100.0.4")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert "expected mapped project p-admin" in capsys.readouterr().out


def test_match_error_cidr_same_vlan_differs(h, capsys):
    src_net(h)
    d = h.dst.add_network("v101", segid=101)
    h.dst.add_subnet(d, "10.100.0.0/24")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert "cidr 10.100.0.0/24 exists on dest in v101 (vlan 101) but source vlan is 100" in capsys.readouterr().out
    # the same CIDR on an overlay (not physnet) network is not a conflict
    h.dst.networks_.pop(d.id)
    g = h.dst.add_network("tenant", network_type="geneve", segid=5)
    h.dst.add_subnet(g, "10.100.0.0/24")
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0


def test_match_flat_key(h, capsys):
    src_net(h, name="flat-net", network_type="flat", segid=None)
    d = h.dst.add_network("flat-dst", network_type="flat", segid=None)
    ds = h.dst.add_subnet(d, "10.100.0.0/24", pools=[{"start": "10.100.0.4", "end": "10.100.0.4"}])
    dest_meta(h, d, ds, "10.100.0.4")
    assert h.sync("--network", "flat-net", "--dry-run") == 0
    out = capsys.readouterr().out
    # vlan only (user decision 2026-12-18): flat is skipped with a WARN, never synced
    assert "skip (not vlan)" in out and "network type flat: skipped (net-sync handles vlan only)" in out
    assert not created_calls(h, "create_network")


def test_match_refuses_geneve_vxlan_multisegment(h, capsys):
    h.src.new_agent("net1")  # a real source cloud always reports agents (empty list = non-admin)
    for i, t in enumerate(("geneve", "vxlan")):
        net = h.src.add_network(f"ov-{t}", network_type=t, segid=50 + i)
        h.src.add_subnet(net, f"10.{60 + i}.0.0/24")
        assert h.sync("--network", f"ov-{t}", "--dry-run") == 0  # vlan only: skipped, not an ERROR
        out = capsys.readouterr().out
        assert f"network type {t}: skipped (net-sync handles vlan only)" in out and "skip (not vlan)" in out
    net = h.src.add_network("multi", segid=300, segments=[{"a": 1}, {"b": 2}])
    h.src.add_subnet(net, "10.70.0.0/24")
    assert h.sync("--network", "multi", "--dry-run") == 3
    assert "multi-segment not supported" in capsys.readouterr().out
    net = h.src.add_network("novlan", segid=None)
    h.src.networks_[net.id].segmentation_id = None
    h.src.add_subnet(net, "10.71.0.0/24")
    assert h.sync("--network", "novlan", "--dry-run") == 3
    assert "no segmentation_id" in capsys.readouterr().out


def test_match_reports_existing_metadata_ip_and_pool_warns(h, capsys):
    src_net(h)
    d = h.dst.add_network("vlan100-net", segid=100)
    ds = h.dst.add_subnet(d, "10.100.0.0/24")  # wide pool .2-.254
    meta = next(p for p in h.dst.ports_.values() if p.network_id == d.id)
    meta.fixed_ips.append({"subnet_id": ds.id, "ip_address": "10.100.0.2"})
    # D2: an existing dest network is skipped entirely; a wide pool is only a WARN
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "10.100.0.2 (existing)" in out
    assert "[10.100.0.2-10.100.0.254]" in out
    assert "exists on dest: metadata 10.100.0.2, pool [10.100.0.2-10.100.0.254]; skipped" in out
    assert "existing dest pool has 253 addresses" in out
    assert "rule wants" not in out
    assert not created_calls(h, "create_subnet")


# --------------------------------------------------------------------------- project mapping (S3)
def test_project_map_name_default(h, capsys):
    h.src.add_project("src-pa", "proj-a")
    h.dst.add_project("dst-pa", "proj-a")
    net, _ = src_net(h)
    h.src.networks_[net.id].project_id = "src-pa"
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert dst_networks(h)[0].project_id == "dst-pa"
    assert h.journal("net-sync")["project_map_resolved"] == {"src-pa": "dst-pa"}


def test_project_map_file_overrides(h, tmp_path, capsys):
    h.src.add_project("src-pa", "proj-a")
    h.dst.add_project("dst-pa", "proj-a")
    h.dst.add_project("dst-pa2", "proj-a-dst")
    net, _ = src_net(h)
    h.src.networks_[net.id].project_id = "src-pa"
    m = tmp_path / "map.yaml"
    m.write_text("proj-a: proj-a-dst\n")
    assert h.sync("--network", "vlan100-net", "--project-map", str(m), "-y") == 0
    assert dst_networks(h)[0].project_id == "dst-pa2"
    j = h.journal("net-sync")
    assert j["selection"]["project_map_sha256"] and len(j["selection"]["project_map_sha256"]) == 64
    bad = tmp_path / "bad.yaml"
    bad.write_text("- a\n- b\n")
    assert h.sync("--network", "vlan100-net", "--project-map", str(bad), "--dry-run") == 2
    m.write_text("proj-a: nope\n")
    assert h.sync("--network", "vlan100-net", "--project-map", str(m), "--dry-run") == 3
    assert "--project-map value 'nope': not found in dest" in capsys.readouterr().out


def test_project_map_missing_errors_with_hint(h, capsys):
    h.src.add_project("src-pa", "proj-a")
    net, _ = src_net(h)
    h.src.networks_[net.id].project_id = "src-pa"
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert "project 'proj-a' (src-pa) not found in dest; add to --project-map" in capsys.readouterr().out


def test_project_map_ambiguous_domain(h, capsys):
    h.src.domains["dom1"] = "Dom1"
    h.dst.domains["ddom1"] = "Dom1"
    h.dst.domains["ddom2"] = "Dom2"
    h.src.add_project("src-pa", "proj-a", domain_id="dom1")
    h.dst.add_project("dst-1", "proj-a", domain_id="ddom1")
    h.dst.add_project("dst-2", "proj-a", domain_id="ddom2")
    net, _ = src_net(h)
    h.src.networks_[net.id].project_id = "src-pa"
    assert h.sync("--network", "vlan100-net", "-y") == 0  # domain name disambiguates
    assert dst_networks(h)[0].project_id == "dst-1"
    # source in Default: plain name lookup is ambiguous on dest
    h.src.add_project("src-pb", "proj-b")
    h.dst.add_project("dst-b1", "proj-b", domain_id="ddom1")
    h.dst.add_project("dst-b2", "proj-b", domain_id="ddom2")
    net2, _ = src_net(h, name="v101", cidr="10.101.0.0/24", segid=101)
    h.src.networks_[net2.id].project_id = "src-pb"
    assert h.sync("--network", "v101", "--dry-run") == 3
    assert "project 'proj-b' (src-pb) is ambiguous in dest (several domains); add to --project-map" in \
        capsys.readouterr().out


# --------------------------------------------------------------------------- attrs (S1, S7, S12)
def test_attrs_network_copied_fields_incl_mtu(h):
    h.dst.physnet_mtu = 9000
    net, _ = src_net(h, mtu=9000, shared=True, router_external=True, port_security_enabled=False,
                     description="prod web", tags=["team-a"], vlan_transparent=True, dns_domain="example.org.")
    assert h.sync("--network", "vlan100-net", "-y") == 0
    attrs = created_calls(h, "create_network")[0][1]
    assert attrs == {
        "name": "vlan100-net", "provider_network_type": "vlan", "provider_physical_network": "physnet1",
        "provider_segmentation_id": 100, "is_shared": True, "is_router_external": True, "is_admin_state_up": True,
        "description": "prod web", "project_id": "p-admin", "mtu": 9000, "is_port_security_enabled": False,
        "is_vlan_transparent": True, "dns_domain": "example.org.",
    }
    assert ("set_tags", "network", d_id(h), ["team-a", marker(net.id)]) in h.dst.calls
    d = dst_networks(h)[0]
    assert d.mtu == 9000 and marker(net.id) in d.tags


def test_attrs_mtu_rejected_is_clear_error_nothing_created(h, capsys):
    h.dst.physnet_mtu = 1400
    src_net(h)
    assert h.sync("--network", "vlan100-net", "-y") == 3  # ERROR, nothing created (lab OBS-NS3)
    out = capsys.readouterr().out
    assert "dest rejected mtu 1500 for physnet1" in out and "raise physical_network_mtus on dest" in out
    assert "nothing was created on dest" in out and "marked 'aborted'" in out
    assert "BadRequestException: BadRequestException" not in out
    assert not dst_networks(h)
    j = h.journal("net-sync")
    assert j["status"] == "aborted" and j["networks"][0]["apply"]["step"] == "network_creating"
    # the operator raises the dest MTU and reruns the same command: a fresh, clean run
    h.dst.physnet_mtu = 1500
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert "RESUMING" not in capsys.readouterr().out
    assert len(dst_networks(h)) == 1 and dst_networks(h)[0].mtu == 1500
    statuses = sorted(json.load(open(p, encoding="utf-8"))["status"] for p in h.journals("net-sync"))
    assert statuses == ["aborted", "applied"]
    # rollback of the aborted journal has nothing to do
    aborted = next(p for p in h.journals("net-sync") if json.load(open(p, encoding="utf-8"))["status"] == "aborted")
    assert h.sync("--rollback", aborted, "-y") == 0
    assert len(dst_networks(h)) == 1


def test_mtu_rejected_after_other_network_created_is_apply_incomplete(h, capsys):
    h.dst.physnet_mtu = 1500
    src_net(h, name="a-net", cidr="10.110.0.0/24", segid=110)
    src_net(h, name="b-net", cidr="10.111.0.0/24", segid=111, mtu=9000)
    assert h.sync("--network", "a-net", "--network", "b-net", "-y") == 4  # a-net exists on dest
    out = capsys.readouterr().out
    assert "FAILED at network 2/2" in out and "dest rejected mtu 9000" in out
    assert h.journal("net-sync")["status"] == "apply_incomplete"
    h.dst.physnet_mtu = 9000
    assert h.sync("--network", "a-net", "--network", "b-net", "-y") == 0
    assert "RESUMING journal" in capsys.readouterr().out
    assert len(dst_networks(h)) == 2


def test_attrs_mtu_heuristic_warn(h, capsys):
    src_net(h)
    h.dst.add_network("old-1400", segid=900, mtu=1400)
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    assert "dest network old-1400 on physnet1 has mtu 1400 < source mtu 1500" in capsys.readouterr().out


def test_attrs_qos_warn_skip(h, capsys):
    src_net(h, qos_policy_id="qos-1")
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert "qos_policy_id qos-1 not copied" in capsys.readouterr().out
    assert "qos_policy_id" not in created_calls(h, "create_network")[0][1]


def test_attrs_subnet_copied_fields_gateway_null_sent(h):
    net, sub = src_net(h)
    s = h.src.subnets_[sub.id]
    s.gateway_ip = None
    s.dns_nameservers = ["8.8.8.8"]
    s.host_routes = [{"destination": "10.9.0.0/16", "nexthop": "10.100.0.9"}]
    s.service_types = ["compute:nova"]
    s.description = "web subnet"
    s.tags = ["x"]
    assert h.sync("--network", "vlan100-net", "-y") == 0
    attrs = created_calls(h, "create_subnet")[0][1]
    assert "gateway_ip" in attrs and attrs["gateway_ip"] is None
    assert attrs["allocation_pools"] == [{"start": "10.100.0.4", "end": "10.100.0.4"}]
    for k, v in {"name": "sub-vlan100-net", "cidr": "10.100.0.0/24", "ip_version": 4, "dns_nameservers": ["8.8.8.8"],
                 "host_routes": [{"destination": "10.9.0.0/16", "nexthop": "10.100.0.9"}],
                 "service_types": ["compute:nova"], "description": "web subnet", "is_dhcp_enabled": True}.items():
        assert attrs[k] == v, k
    assert "tags" not in attrs
    st = [c for c in h.dst.calls if c[0] == "set_tags" and c[1] == "subnet"]
    assert st and st[0][3] == ["x", marker(sub.id)]
    # the SDK really serializes gateway_ip=None as JSON null
    from openstack.network.v2 import subnet as sdk_subnet

    assert sdk_subnet.Subnet.new(gateway_ip=None)._body.dirty == {"gateway_ip": None}


def test_subnet_pool_is_empty_when_dhcp_disabled(h):
    net, sub = src_net(h)
    h.src.subnets_[sub.id].enable_dhcp = False
    assert h.sync("--network", "vlan100-net", "-y") == 0
    d = dst_networks(h)[0]
    ds = next(s for s in h.dst.subnets_.values() if s.network_id == d.id)
    assert ds.allocation_pools == [] and ds.enable_dhcp is False
    meta = next(p for p in h.dst.ports_.values() if p.network_id == d.id)
    assert meta.fixed_ips == []
    assert h.journal("net-sync")["networks"][0]["apply"]["step"] == "done"


def test_ipv6_subnet_skipped_v6_only_network_skipped(h, capsys):
    net, _ = src_net(h)
    h.src.add_subnet(net, "2001:db8:1::/64", name="v6")
    v6only = h.src.add_network("v6only", segid=600)
    h.src.add_subnet(v6only, "2001:db8:2::/64")
    assert h.sync("--network", "vlan100-net", "--network", "v6only", "-y") == 0
    out = capsys.readouterr().out
    assert "IPv6 subnet 2001:db8:1::/64 skipped" in out
    assert "no IPv4 subnet: network skipped" in out and "skip (IPv6 only)" in out
    assert len(created_calls(h, "create_network")) == 1
    assert [c[1]["cidr"] for c in created_calls(h, "create_subnet")] == ["10.100.0.0/24"]


# --------------------------------------------------------------------------- metadata IP (S6)
def _p(pid, ips, owner="compute:nova", aap=(), name=""):
    return NS(id=pid, name=name, device_owner=owner, fixed_ips=[{"subnet_id": "s", "ip_address": i} for i in ips],
              allowed_address_pairs=[{"ip_address": a} for a in aap])


SUB = NS(id="s", cidr="10.0.0.0/24", gateway_ip="10.0.0.1")


def test_metadata_ip_default_is_network_plus_4():
    ch = metadata_ip.choose_all([], [SUB], [], [], 3)["s"]
    assert (ch.ip, ch.why_not_first) == ("10.0.0.4", "-")


def test_metadata_ip_walks_up_over_source_dhcp_port_and_explains():
    src = [_p("d1", ["10.0.0.2"], "network:dhcp"), _p("d2", ["10.0.0.3"], "network:dhcp"),
           _p("d3", ["10.0.0.4"], "network:dhcp", name="dhcp-3")]
    ch = metadata_ip.choose_all(src, [SUB], [], [], 3)["s"]
    assert ch.ip == "10.0.0.5"
    assert ch.why_not_first == "10.0.0.4: used by SOURCE port dhcp-3 (network:dhcp)"


def test_metadata_ip_skips_source_aap_dest_port_gateway_exclude():
    src = [_p("vm", ["10.0.0.50"], aap=["10.0.0.4"], name="lb")]
    ch = metadata_ip.choose_all(src, [SUB], [], [], 3)["s"]
    assert (ch.ip, ch.why_not_first) == ("10.0.0.5", "10.0.0.4: allowed_address_pair of SOURCE port lb")
    dst = [NS(id="dp", name="vm-dst", device_owner="compute:nova",
              fixed_ips=[{"subnet_id": "dst-sub", "ip_address": "10.0.0.4"}], allowed_address_pairs=[]),
           NS(id="meta", name="", device_owner="network:distributed",
              fixed_ips=[{"subnet_id": "dst-sub", "ip_address": "10.0.0.5"}], allowed_address_pairs=[])]
    ch = metadata_ip.choose_all([], [SUB], dst, [], 3)["s"]
    assert (ch.ip, ch.why_not_first) == ("10.0.0.5", "10.0.0.4: used by DEST port vm-dst (compute:nova)")
    gw = NS(id="s", cidr="10.0.0.0/24", gateway_ip="10.0.0.4")
    ch = metadata_ip.choose_all([], [gw], [], [], 3)["s"]
    assert (ch.ip, ch.why_not_first) == ("10.0.0.5", "10.0.0.4: gateway")
    ch = metadata_ip.choose_all([], [SUB], [], ipplan.parse_exclude(["10.0.0.4-10.0.0.9"]), 3)["s"]
    assert (ch.ip, ch.why_not_first) == ("10.0.0.10", "10.0.0.4: excluded by --exclude")


def test_metadata_ip_run_skip_uses_bisect():
    n = ipaddress.ip_network("10.0.0.0/24")
    occ = ipplan.Occupied(net=n)
    for i in range(4, 200):
        occ.add(int(n.network_address) + i, {"kind": "port", "port_id": "x"})
    occ.add(int(n.network_address) + 201, {"kind": "port", "port_id": "y"})
    stats = ipplan.WalkStats()
    assert ipplan.ip_str(ipplan.pick_up(occ, 3, stats=stats)) == "10.0.0.200"
    assert stats.iterations == 2  # one jump over the 196-address run, not 196 steps


def test_metadata_ip_none_errors(h, capsys):
    net, sub = src_net(h, cidr="10.100.0.0/29")
    # /29: .1 gw, .2-.6 usable; fill .4-.6 with source ports
    for i in (4, 5, 6):
        h.src.add_port(net, [(sub, f"10.100.0.{i}")])
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert "no assignable address for metadata port in 10.100.0.0/29" in capsys.readouterr().out


def test_metadata_skip_first_param(h, capsys):
    src_net(h)
    assert h.sync("--network", "vlan100-net", "--metadata-skip-first", "9", "-y") == 0
    ds = next(iter(h.dst.subnets_.values()))
    assert ds.allocation_pools == [{"start": "10.100.0.10", "end": "10.100.0.10"}]
    assert h.journal("net-sync")["selection"]["metadata_skip_first"] == 9
    ch = metadata_ip.choose_all([], [SUB], [], [], 0)["s"]
    assert ch.ip == "10.0.0.2" and ch.why_not_first == "10.0.0.1: gateway"


# --------------------------------------------------------------------------- create / verify (§7.3-7.5)
def test_create_subnet_single_pool_yields_metadata_ip(h, capsys):
    src_net(h)
    assert h.sync("--network", "vlan100-net", "-y") == 0
    d = dst_networks(h)[0]
    ds = next(s for s in h.dst.subnets_.values() if s.network_id == d.id)
    meta = [p for p in h.dst.ports_.values() if p.network_id == d.id and p.device_owner == "network:distributed"]
    assert len(meta) == 1 and meta[0].fixed_ips == [{"subnet_id": ds.id, "ip_address": "10.100.0.4"}]
    se = h.journal("net-sync")["networks"][0]["subnets"][0]
    assert se["metadata_ip"] == se["metadata_ip_actual"] == "10.100.0.4" and se["step"] == "created"
    out = capsys.readouterr().out
    assert "pool [10.100.0.4] metadata 10.100.0.4 OK" in out and "N3 done" in out
    assert f"find DHCP_Options external_ids:subnet_id={ds.id}" in out


def test_verify_fails_when_metadata_ip_differs(h, capsys, monkeypatch):
    src_net(h)
    monkeypatch.setattr(h.dst, "_alloc_from_pool", lambda s: "10.100.0.77")
    assert h.sync("--network", "vlan100-net", "-y") == 4
    out = capsys.readouterr().out
    assert "has 10.100.0.77 on 10.100.0.0/24, expected 10.100.0.4" in out
    assert h.journal("net-sync")["networks"][0]["apply"]["step"] == "subnets_created"


def test_verify_pool_only_when_no_distributed_port(h, capsys):
    h.dst = FakeCloud(h.clock, ovn=False)
    h.dst.new_agent("cmp1", agent_type="Open vSwitch agent")  # not OVN, but an unfiltered agent list
    src_net(h)
    assert h.sync("--network", "vlan100-net", "-y") == 0
    out = capsys.readouterr().out
    assert "dest has no alive 'OVN Controller agent' / 'OVN Controller Gateway agent'" in out
    assert "verified pool only" in out
    assert h.journal("net-sync")["networks"][0]["apply"]["step"] == "done"


def test_dest_cannot_autoallocate_after_metadata(h):
    src_net(h)
    assert h.sync("--network", "vlan100-net", "-y") == 0
    d = dst_networks(h)[0]
    ds = next(s for s in h.dst.subnets_.values() if s.network_id == d.id)
    with pytest.raises(exceptions.ConflictException) as ei:
        h.dst.create_port(d.id)
    assert "No more IP addresses available" in str(ei.value)
    p = h.dst.create_port(d.id, fixed_ips=[{"subnet_id": ds.id, "ip_address": "10.100.0.20"}])
    assert p.fixed_ips[0]["ip_address"] == "10.100.0.20"


# --------------------------------------------------------------------------- preflight (S5, S9, P0, P12)
def test_dhcp_not_relocated_is_planned_not_warned(h, capsys):
    """net-sync relocates the DHCP ports itself (DESIGN-NETSYNC-DHCPMOVE D1)."""
    src_net(h, relocated=False)
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "not relocated" not in out
    assert "DHCP-MOVE PLAN" in out and "DHCP-MOVE: 2 ports to change" in out
    assert "10.100.0.4" in out


def test_preflight_same_cloud_refused(h, capsys):
    src_net(h)
    h.rc_files["dst.rc"]["OS_AUTH_URL"] = "https://SRC.example:5000/"
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert "same cloud" in capsys.readouterr().out


def test_dst_rc_required(h, capsys):
    src_net(h)
    assert h.run("net-sync", "--src-rc", "src.rc", "--network", "vlan100-net", "--dry-run") == 2
    assert h.run("net-sync", "--src-rc", "src.rc", "--dst-rc", "missing.rc", "--network", "vlan100-net",
                 "--dry-run") == 2
    assert "rc file not found" in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["--dry-run", "-y"])
@pytest.mark.parametrize("resource", ["network", "subnet", "port"])
def test_preflight_quota_blocks_without_writes(h, capsys, mode, resource):
    src_net(h)
    h.dst.quotas["p-admin"] = {r: {"limit": -1, "used": 9} for r in ("network", "subnet", "port")}
    h.dst.quotas["p-admin"][resource] = {"limit": 2, "used": 1, "reserved": 1}
    assert h.sync("--network", "vlan100-net", mode) == 3
    out = capsys.readouterr().out
    assert f"dest quota {resource} of project p-admin: used 1 + reserved 1 + 1 to create > limit 2" in out
    assert not created_calls(h, "create_network")
    assert not h.journals("net-sync")


@pytest.mark.parametrize("mode", ["--dry-run", "-y"])
def test_preflight_quota_unreadable_blocks(h, capsys, monkeypatch, mode):
    src_net(h)
    def denied(pid):
        raise exceptions.ForbiddenException("quota access denied")
    monkeypatch.setattr(h.dst, "quota_details", denied)
    assert h.sync("--network", "vlan100-net", mode) == 3
    assert "cannot read dest quota" in capsys.readouterr().out
    assert not created_calls(h, "create_network")
    assert not h.journals("net-sync")


@pytest.mark.parametrize("details", [{}, {"limit": 10}, {"limit": 10, "used": 0, "reserved": -1}])
def test_preflight_quota_incomplete_blocks(h, details):
    src_net(h)
    h.dst.quotas["p-admin"] = {r: details for r in ("network", "subnet", "port")}
    assert h.sync("--network", "vlan100-net", "-y") == 3
    assert not created_calls(h, "create_network")


@pytest.mark.parametrize("limit", [-1, 2])
def test_preflight_quota_unlimited_or_exact_capacity(h, limit):
    src_net(h)
    h.dst.quotas["p-admin"] = {r: {"limit": limit, "used": 0, "reserved": 1}
                               for r in ("network", "subnet", "port")}
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert created_calls(h, "create_network")


# --------------------------------------------------------------------------- journal / resume (S4)
def crash(cloud, method, after=True):
    orig = getattr(cloud, method)
    state = {"armed": True}

    def wrapper(*a, **kw):
        if state["armed"]:
            state["armed"] = False
            if after:
                orig(*a, **kw)
            raise KeyboardInterrupt()
        return orig(*a, **kw)

    setattr(cloud, method, wrapper)


def test_apply_writes_network_creating_before_call(h):
    src_net(h)
    seen = []
    orig = h.dst.create_network
    orig_sub = h.dst.create_subnet

    def spy(attrs):
        seen.append(json.load(open(h.journals("net-sync")[0], encoding="utf-8"))["networks"][0]["apply"]["step"])
        return orig(attrs)

    def spy_sub(attrs):
        seen.append(json.load(open(h.journals("net-sync")[0], encoding="utf-8"))["networks"][0]["subnets"][0]["step"])
        return orig_sub(attrs)

    h.dst.create_network = spy
    h.dst.create_subnet = spy_sub
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert seen == ["network_creating", "subnet_creating"]


def test_resume_adopts_network_by_tag(h, capsys):
    net, _ = src_net(h)
    crash(h.dst, "set_tags")  # network created and tagged, crash before the journal records it
    assert h.sync("--network", "vlan100-net", "-y") == 4
    j = h.journal("net-sync")
    assert j["networks"][0]["apply"]["step"] == "network_creating" and j["networks"][0]["dst"]["id"] is None
    capsys.readouterr()
    assert h.sync("--network", "vlan100-net", "-y") == 0
    out = capsys.readouterr().out
    assert "RESUMING journal" in out and "adopting dest network" in out
    assert len(dst_networks(h)) == 1
    assert h.journal("net-sync")["networks"][0]["dst"]["id"] == dst_networks(h)[0].id


def test_resume_adopts_by_name_when_no_tag_and_empty(h, capsys):
    net, _ = src_net(h)
    crash(h.dst, "set_tags", after=False)  # network created, tags never set
    assert h.sync("--network", "vlan100-net", "-y") == 4
    d = dst_networks(h)[0]
    assert marker(net.id) not in d.tags
    capsys.readouterr()
    assert h.sync("--network", "vlan100-net", "-y") == 3
    out = capsys.readouterr().out
    assert "only if you verified this exact network" in out
    assert len(dst_networks(h)) == 1 and marker(net.id) not in h.dst.networks_[d.id].tags
    h.dst.networks_[d.id].tags = [marker(net.id)]
    assert h.sync("--network", "vlan100-net", "-y") == 0


def test_resume_adopts_subnet_by_cidr_checks_pool(h, capsys):
    src_net(h)
    crash(h.dst, "create_subnet")
    assert h.sync("--network", "vlan100-net", "-y") == 4
    assert h.journal("net-sync")["networks"][0]["subnets"][0]["step"] == "subnet_creating"
    ds = next(iter(h.dst.subnets_.values()))
    ds.allocation_pools = [{"start": "10.100.0.4", "end": "10.100.0.9"}]
    capsys.readouterr()
    assert h.sync("--network", "vlan100-net", "-y") == 4
    assert "expected [10.100.0.4]" in capsys.readouterr().out
    ds.allocation_pools = [{"start": "10.100.0.4", "end": "10.100.0.4"}]
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert "adopted (pool [10.100.0.4])" in capsys.readouterr().out
    assert len(h.dst.subnets_) == 1


def test_resume_errors_when_dest_resource_deleted(h, capsys):
    src_net(h)
    crash(h.dst, "create_subnet", after=False)
    assert h.sync("--network", "vlan100-net", "-y") == 4
    d = dst_networks(h)[0]
    h.dst.delete_network(d.id)
    capsys.readouterr()
    assert h.sync("--network", "vlan100-net", "-y") == 4
    assert f"dest resource deleted outside tool: network {d.id}" in capsys.readouterr().out


def test_tags_via_create_or_set_tags_fallback(h):
    """Tags are never in the POST (kolla 2026.1 answers 400 even with 'tag-creation' listed, lab
    BUG-NS1): network and subnet are created bare and tagged right after with set_tags."""
    assert "tag-creation" in h.dst.ext and h.dst.reject_tags_in_post
    net, sub = src_net(h)
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert "tags" not in created_calls(h, "create_network")[0][1]
    assert "tags" not in created_calls(h, "create_subnet")[0][1]
    st = created_calls(h, "set_tags")
    assert [(c[1], c[3][-1]) for c in st] == [("network", marker(net.id)), ("subnet", marker(sub.id))]
    d = dst_networks(h)[0]
    assert marker(net.id) in d.tags
    assert marker(sub.id) in next(s for s in h.dst.subnets_.values() if s.network_id == d.id).tags
    # a dest without 'tag-creation' behaves the same
    h2_net, _ = src_net(h, name="v101", cidr="10.101.0.0/24", segid=101)
    h.dst.ext.discard("tag-creation")
    assert h.sync("--network", "v101", "-y") == 0
    assert marker(h2_net.id) in next(n for n in dst_networks(h) if n.segmentation_id == 101).tags


def test_post_with_tags_rejected_by_dest_like_kolla_2026_1(h):
    """The fake dest rejects tags in POST with the exact Neutron 28 message, as seen on the lab."""
    import pytest

    with pytest.raises(exceptions.BadRequestException) as ei:
        h.dst.create_network({"name": "x", "provider_network_type": "vlan", "provider_physical_network": "physnet1",
                              "provider_segmentation_id": 999, "tags": ["a"]})
    assert "Attribute 'tags' not allowed in POST" in str(ei.value)


def test_resume_after_crash_between_subnet_create_and_set_tags(h, capsys):
    net, sub = src_net(h)
    orig = h.dst.set_tags
    state = {"n": 0}

    def crash_on_subnet_tags(kind, rid, tags):
        if kind == "subnet" and state["n"] == 0:
            state["n"] += 1
            raise KeyboardInterrupt()
        return orig(kind, rid, tags)

    h.dst.set_tags = crash_on_subnet_tags
    assert h.sync("--network", "vlan100-net", "-y") == 4
    ds = next(iter(h.dst.subnets_.values()))
    assert marker(sub.id) not in ds.tags
    capsys.readouterr()
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert "adopted (pool [10.100.0.4])" in capsys.readouterr().out
    assert marker(sub.id) in h.dst.subnets_[ds.id].tags and len(h.dst.subnets_) == 1


# --------------------------------------------------------------------------- rollback (S4, S13)
def test_rollback_refuses_when_vm_port_present(h, capsys):
    src_net(h)
    assert h.sync("--network", "vlan100-net", "-y") == 0
    d = dst_networks(h)[0]
    vm = h.dst.add_port(d, [], owner="compute:nova")
    path = h.journals("net-sync")[0]
    capsys.readouterr()
    assert h.sync("--rollback", path, "--dry-run") == 3
    assert "network in use: 1 ports (compute:nova)" in capsys.readouterr().out
    assert h.sync("--rollback", path, "-y") == 3  # refused before any delete (review F3)
    assert "network in use" in capsys.readouterr().out
    assert d.id in h.dst.networks_ and not created_calls(h, "delete_subnet")
    assert h.journal("net-sync")["status"] == "applied"  # status unchanged
    h.dst.ports_.pop(vm.id)
    assert h.sync("--rollback", path, "-y") == 0
    assert d.id not in h.dst.networks_


def test_rollback_deletes_subnets_then_network_only_tool_created(h, capsys):
    src_net(h)
    src_net(h, name="v101", cidr="10.101.0.0/24", segid=101)
    assert h.sync("--network", "vlan100-net", "--network", "v101", "-y") == 0
    path = h.journals("net-sync")[0]
    before = set(h.dst.networks_)
    h.dst.calls.clear()
    assert h.sync("--rollback", path, "-y") == 0
    dels = [c[0] for c in h.dst.calls if c[0].startswith("delete_")]
    assert dels == ["delete_subnet", "delete_network", "delete_subnet", "delete_network"]
    assert not (before & set(h.dst.networks_))
    # a dest network that lost the marker tag is not deleted
    src_net(h, name="v102", cidr="10.102.0.0/24", segid=102)
    assert h.sync("--network", "v102", "-y") == 0
    path2 = [p for p in h.journals("net-sync") if p != path][0]
    d = next(n for n in h.dst.networks_.values() if n.segmentation_id == 102)
    d.tags = []
    capsys.readouterr()
    assert h.sync("--rollback", path2, "-y") == 3
    assert "not created by this tool" in capsys.readouterr().out
    assert d.id in h.dst.networks_


def test_rollback_skips_preexisting(h, capsys):
    src_net(h)
    src_net(h, name="v101", cidr="10.101.0.0/24", segid=101)
    pre = h.dst.add_network("pre", segid=101)
    ds = h.dst.add_subnet(pre, "10.101.0.0/24", pools=[{"start": "10.101.0.4", "end": "10.101.0.4"}])
    dest_meta(h, pre, ds, "10.101.0.4")
    assert h.sync("--network", "vlan100-net", "--network", "v101", "-y") == 0
    capsys.readouterr()
    assert h.sync("--rollback", h.journals("net-sync")[0], "-y") == 0
    assert "SKIP (pre-existing)" in capsys.readouterr().out
    assert pre.id in h.dst.networks_


# --------------------------------------------------------------------------- display / secrets (§9, §11)
def test_plan_table_columns_full_uuid(h, capsys):
    net, sub = src_net(h)
    h.src.networks_[net.id].name = ""
    h.src.subnets_[sub.id].name = ""
    assert h.sync("--network", net.id, "--dry-run") == 0
    out = capsys.readouterr().out
    header = next(line for line in out.splitlines() if line.startswith("SRC PROJECT -> DST PROJECT"))
    cols = ["SRC PROJECT -> DST PROJECT", "NETWORK", "VLAN", "MTU", "ACTION", "SUBNET", "CIDR", "DHCP", "SRC POOLS",
            "DST POOL", "METADATA IP", "WHY NOT FIRST IP"]
    pos = [header.index(c) for c in cols]
    assert pos == sorted(pos)
    assert net.id in out and sub.id in out
    assert "10.100.0.2-10.100.0.200" in out and "[10.100.0.4]" in out


def test_failed_block_lists_created_dest_ids(h, capsys):
    src_net(h)
    src_net(h, name="v101", cidr="10.101.0.0/24", segid=101)
    orig = h.dst.create_subnet
    n = {"i": 0}

    def second_fails(attrs):
        n["i"] += 1
        if n["i"] == 2:
            raise exceptions.ConflictException(message="overlapping CIDR")
        return orig(attrs)

    h.dst.create_subnet = second_fails
    assert h.sync("--network", "vlan100-net", "--network", "v101", "-y") == 4
    out = capsys.readouterr().out
    block = out[out.index("FAILED at network 2/2"):]
    order = [e["src"]["name"] for e in h.journal("net-sync")["networks"]]
    assert order == ["v101", "vlan100-net"]  # sorted by name
    first = next(x for x in h.dst.networks_.values() if x.segmentation_id == 101)
    second = next(x for x in h.dst.networks_.values() if x.segmentation_id == 100)
    first_sub = next(s for s in h.dst.subnets_.values() if s.network_id == first.id)
    assert "subnet=10.100.0.0/24" in block
    assert f"network {first.id} (v101)" in block and f"subnet {first_sub.id} (10.101.0.0/24)" in block
    assert f"network {second.id} (vlan100-net)" in block
    assert "not created : 0 networks" in block
    assert "rollback    : neutron-migrate net-sync" in block and "continue    :" in block
    assert "(not replanned)" in block


def test_journal_never_contains_passwords_two_clouds(h):
    src_net(h)
    assert h.sync("--network", "vlan100-net", "-y") == 0
    text = open(h.journals("net-sync")[0], encoding="utf-8").read()
    assert SRC_PASSWORD not in text and DST_PASSWORD not in text
    j = json.loads(text)
    assert j["schema"] == 2 and j["tool"] == "net-sync"
    assert j["src"]["auth_url"].startswith("https://src") and j["dst"]["auth_url"].startswith("https://dst")


def test_netsync_uses_dhcpmove_moved_ports(h, capsys):
    """End to end: dhcp-move frees .2/.3, then net-sync pins the dest metadata port to .4."""
    two_agent_network(h, name="vlan100-net", cidr="10.100.0.0/24")
    assert h.dhcp("--network", "vlan100-net", "-y") == 0
    assert h.sync("--network", "vlan100-net", "-y") == 0
    d = dst_networks(h)[0]
    meta = next(p for p in h.dst.ports_.values() if p.network_id == d.id)
    assert meta.fixed_ips[0]["ip_address"] == "10.100.0.4"


def test_aap_covering_subnet_is_error_source_and_dest(h, capsys):
    net, sub = src_net(h)
    vm = h.src.add_port(net, [(sub, "10.100.0.50")], name="fw-src", aap=["0.0.0.0/0"])
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    out = capsys.readouterr().out
    assert (f"SOURCE port fw-src ({vm.id}) (compute:nova): AAP 0.0.0.0/0 covers the whole subnet 10.100.0.0/24; "
            "change the port's allowed_address_pairs to specific IPs and rerun") in out
    h.src.ports_[vm.id].allowed_address_pairs = [{"ip_address": "10.100.0.4/31"}]  # smaller: occupied range
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    assert "10.100.0.6" in capsys.readouterr().out
    # DEST side (pre-existing dest network matched by VLAN, resumable case uses the same check)
    d = h.dst.add_network("vlan100-net", segid=100)
    ds = h.dst.add_subnet(d, "10.100.0.0/24", pools=[{"start": "10.100.0.6", "end": "10.100.0.6"}])
    dp = h.dst.add_port(d, [(ds, "10.100.0.30")], name="fw-dst", aap=["10.100.0.0/23"])
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert f"DEST port fw-dst ({dp.id}) (compute:nova): AAP 10.100.0.0/23 covers the whole subnet" in         capsys.readouterr().out


def test_resume_netsync_when_selection_covers_journal(h, capsys):
    src_net(h)
    crash(h.dst, "create_subnet", after=False)
    assert h.sync("--network", "vlan100-net", "-y") == 4
    path = h.journals("net-sync")[0]
    src_net(h, name="v101", cidr="10.101.0.0/24", segid=101)
    capsys.readouterr()
    assert h.sync("--network", "vlan100-net", "--network", "v101", "-y") == 0
    out = capsys.readouterr().out
    assert "RESUMING journal" in out and "not in the resumed journal, left for the next run: v101" in out
    assert len(dst_networks(h)) == 1
    # different dest physnet = different transaction -> conflict naming the journal (nothing touched)
    crash(h.dst, "create_subnet", after=False)
    assert h.sync("--network", "v101", "-y") == 4
    capsys.readouterr()
    assert h.sync("--network", "v101", "--dst-physnet", "physnet2", "-y") == 3
    assert "incomplete journal touches the same source network(s)" in capsys.readouterr().out
    assert path in h.journals("net-sync")
