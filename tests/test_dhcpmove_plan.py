"""dhcp-move: selection, planning, preflight, display (dry-run paths)."""

import uuid

from conftest import two_agent_network

from neutron_migrate.dhcpmove.inventory import expected_device_id
from neutron_migrate.neutron_ops import RESERVED_DHCP_PORT


def test_dry_run_plans_last_ips(h, capsys):
    t = two_agent_network(h)
    assert h.dhcp("--network", "net-a", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "10.0.0.2" in out and "10.0.0.254" in out and "10.0.0.253" in out
    assert "PLAN: 2 ports to change, 0 skipped" in out
    assert not h.journals()  # dry-run writes nothing
    assert h.src.port(t["p1"].id).fixed_ips[0]["ip_address"] == "10.0.0.2"


def test_second_run_plans_nothing(h, capsys):
    two_agent_network(h)
    assert h.dhcp("--network", "net-a", "-y") == 0
    capsys.readouterr()
    n_journals = len(h.journals())
    assert h.dhcp("--network", "net-a", "--dry-run") == 0
    assert "No IP changes planned" in capsys.readouterr().out
    assert h.dhcp("--network", "net-a", "-y") == 0
    assert "No IP changes planned" in capsys.readouterr().out
    assert len(h.journals()) == n_journals  # no new journal


def test_ipv6_subnet_skipped_with_warning_not_error(h, capsys):
    t = two_agent_network(h)
    c = h.src
    for mode in ("slaac", "dhcpv6-stateful", "dhcpv6-stateless"):
        s6 = c.add_subnet(t["net"], f"2001:db8:{len(mode)}::/64", name=f"v6-{mode}", ipv6_address_mode=mode)
        c.ports_[t["p1"].id].fixed_ips.append({"subnet_id": s6.id, "ip_address": f"2001:db8:{len(mode)}::2"})
    v6_before = [f for f in c.port(t["p1"].id).fixed_ips if ":" in f["ip_address"]]
    assert h.dhcp("--network", "net-a", "-y") == 0
    out = capsys.readouterr().out
    assert out.count("IPv6 out of scope") == 3
    assert "ERROR" not in out
    after = c.port(t["p1"].id).fixed_ips
    assert [f for f in after if ":" in f["ip_address"]] == v6_before
    assert {f["ip_address"] for f in after if ":" not in f["ip_address"]} == {"10.0.0.254"}


def test_project_403_falls_back_to_ids(h, capsys):
    pid = str(uuid.uuid4())
    h.src.add_project(pid, "proj-a")
    t = two_agent_network(h)
    h.src.networks_[t["net"].id].project_id = pid
    h.src.identity_forbidden = True
    assert h.dhcp("--project", pid, "--dry-run") == 0
    out = capsys.readouterr().out
    assert "using '" + pid + "' as project ID" in out
    assert "10.0.0.254" in out
    # a name cannot be resolved without identity -> ERROR, exit 3
    assert h.dhcp("--project", "proj-a", "--dry-run") == 3
    assert "pass the project ID" in capsys.readouterr().out


def test_network_name_resolved_after_project_filter(h, capsys):
    pa, pb = str(uuid.uuid4()), str(uuid.uuid4())
    h.src.add_project(pa, "proj-a")
    h.src.add_project(pb, "proj-b")
    t1 = two_agent_network(h, name="web", segid=101)
    t2 = two_agent_network(h, name="web", cidr="10.1.0.0/24", segid=102)
    h.src.networks_[t1["net"].id].project_id = pa
    h.src.networks_[t2["net"].id].project_id = pb
    assert h.dhcp("--project", "proj-a", "--network", "web", "--dry-run") == 0
    out = capsys.readouterr().out
    assert t1["net"].id in out or "10.0.0.254" in out
    assert "10.1.0.254" not in out
    # without project filter the name is ambiguous
    assert h.dhcp("--network", "web", "--dry-run") == 3
    assert "ambiguous" in capsys.readouterr().out


def test_ports_queried_per_network(h):
    two_agent_network(h)
    two_agent_network(h, name="net-b", cidr="10.1.0.0/24", segid=101)
    h.src.calls.clear()
    assert h.dhcp("--network", "net-a", "--network", "net-b", "--dry-run") == 0
    port_calls = [c for c in h.src.calls if c[0] == "ports_of"]
    assert port_calls and all(c[1] for c in port_calls)  # always filtered by network_id
    assert {c[1] for c in port_calls} == {n.id for n in h.src.networks_.values()}


def test_preflight_refuses_stale_reserved_port(h, capsys):
    t = two_agent_network(h)
    h.src.ports_[t["p2"].id].device_id = RESERVED_DHCP_PORT
    h.src.bindings[t["net"].id].remove(t["a2"].id)
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    out = capsys.readouterr().out
    assert "reserved_dhcp_port" in out and "ERROR" in out
    assert not h.journals()


def test_preflight_refuses_dead_or_admin_down_agent(h, capsys):
    t = two_agent_network(h)
    h.src.agents_[t["a2"].id].alive = False
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    assert "not alive" in capsys.readouterr().out
    h.src.agents_[t["a2"].id].alive = True
    h.src.agents_[t["a2"].id].admin_state_up = False
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    assert "admin-down" in capsys.readouterr().out
    h.src.agents_[t["a2"].id].admin_state_up = True
    h.src.agents_[t["a2"].id].heartbeat_at = "2020-01-01 00:00:00"
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    assert "last heartbeat" in capsys.readouterr().out


def test_preflight_refuses_orphan_dhcp_port(h, capsys):
    t = two_agent_network(h)
    h.src.ports_[t["p2"].id].device_id = "dhcp-something-else"
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    out = capsys.readouterr().out
    assert "orphan DHCP port" in out
    # agent hosting without a port -> WARN only
    h.src.ports_[t["p2"].id].device_id = expected_device_id("net2", t["net"].id)
    a3 = h.src.new_agent("net3")
    h.src.bindings[t["net"].id].append(a3.id)
    assert h.dhcp("--network", "net-a", "--dry-run") == 0
    assert "agent on net3 hosts the network but has no DHCP port: skipped" in capsys.readouterr().out


def test_preflight_refuses_network_admin_down(h, capsys):
    t = two_agent_network(h)
    h.src.networks_[t["net"].id].admin_state_up = False
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    assert "admin_state_up=False" in capsys.readouterr().out


def test_preflight_refuses_routed_network(h, capsys):
    t = two_agent_network(h)
    h.src.subnets_[t["sub"].id].segment_id = "seg-1"
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    assert "routed network" in capsys.readouterr().out


def test_preflight_warns_single_agent_and_flat_vlan(h, capsys):
    c = h.src
    a1 = c.new_agent("net1")
    net = c.add_network("flat-net", network_type="flat", segid=None)
    sub = c.add_subnet(net, "10.9.0.0/24")
    c.add_dhcp_port(net, a1, [(sub, "10.9.0.2")])
    assert h.dhcp("--network", "flat-net", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "single DHCP agent" in out
    assert "provider flat network: physical devices may use the top addresses; consider --exclude" in out


def test_expected_device_id_uses_short_hostname():
    net = "11111111-2222-3333-4444-555555555555"
    short = expected_device_id("net1", net)
    assert short == f"dhcp{uuid.uuid5(uuid.NAMESPACE_DNS, 'net1')}-{net}"
    assert expected_device_id("net1.example.com", net) == short


def test_plan_table_two_ips_same_subnet_two_rows(h, capsys):
    c = h.src
    a1 = c.new_agent("net1")
    net = c.add_network("net-two")
    sub = c.add_subnet(net, "10.0.0.0/24", name="sub-two")
    c.add_dhcp_port(net, a1, [(sub, "10.0.0.2"), (sub, "10.0.0.3")])
    assert h.dhcp("--network", "net-two", "--dry-run") == 0
    rows = [line for line in capsys.readouterr().out.splitlines() if "sub-two" in line and "net1" in line]
    assert len(rows) == 2
    assert "10.0.0.2" in rows[0] and "10.0.0.254" in rows[0]
    assert "10.0.0.3" in rows[1] and "10.0.0.253" in rows[1]


def test_plan_table_full_uuid_no_truncation(h, capsys):
    t = two_agent_network(h)
    h.src.subnets_[t["sub"].id].name = ""
    assert h.dhcp("--network", "net-a", "--dry-run") == 0
    out = capsys.readouterr().out
    for full in (t["p1"].id, t["p2"].id, t["sub"].id):
        assert full in out
    assert "WHY NOT LAST IP" in out


def test_preflight_table_ips_as_list(h, capsys):
    t = two_agent_network(h)
    c = h.src
    stale = c.add_port(t["net"], [(t["sub"], "10.0.0.20"), (t["sub"], "10.0.0.21")], owner="network:dhcp",
                       device_id=RESERVED_DHCP_PORT)
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    out = capsys.readouterr().out
    assert "LEVEL" in out and "NETWORK" in out and "SUBNET" in out and "PORT" in out and "REASON" in out
    assert "10.0.0.20, 10.0.0.21" in out
    assert "{'subnet_id'" not in out
    assert stale.id in out


def test_skip_line_printed_for_noop(h, capsys):
    t = two_agent_network(h)
    h.src.ports_[t["p1"].id].fixed_ips[0]["ip_address"] = "10.0.0.254"
    assert h.dhcp("--network", "net-a", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "(no change)" in out and "PLAN: 1 ports to change, 1 skipped" in out
    assert h.dhcp("--network", "net-a", "-y", "--pause", "0") == 0
    out = capsys.readouterr().out
    assert "SKIP (already at target)" in out
    assert h.journal()["ports"][0]["apply"]["step"] in ("skipped", "applied")
    assert sorted(e["apply"]["step"] for e in h.journal()["ports"]) == ["applied", "skipped"]


def test_all_output_single_stream_order(h, capsys):
    t = two_agent_network(h)
    h.src.agents_[t["a2"].id].alive = False
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    cap = capsys.readouterr()
    assert cap.err == ""
    out = cap.out
    assert out.index("PLAN") < out.index("PREFLIGHT") < out.index("ERROR: preflight found errors")


def test_impact_warning_isolated_subnet_and_dns(h, capsys):
    t = two_agent_network(h)
    for i in range(3):
        h.src.add_port(t["net"], [(t["sub"], f"10.0.0.{30 + i}")])
    assert h.dhcp("--network", "net-a", "--dry-run") == 0
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if x.startswith("IMPACT"))
    assert "IMPACT net-a/sub-net-a: 4 VM ports" in line
    assert "subnet isolated" in line
    assert "no dns_nameservers and 2 DHCP ports" in line
    assert "dhclient -r && dhclient" in line
    # router interface on the gateway -> not isolated; dns set -> no DNS warning
    h.src.add_port(t["net"], [(t["sub"], "10.0.0.1")], owner="network:router_interface")
    h.src.subnets_[t["sub"].id].dns_nameservers = ["8.8.8.8"]
    assert h.dhcp("--network", "net-a", "--dry-run") == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("IMPACT"))
    assert "subnet isolated" not in line and "no dns_nameservers" not in line


def test_aap_covering_subnet_is_preflight_error(h, capsys):
    t = two_agent_network(h)
    fw = h.src.add_port(t["net"], [(t["sub"], "10.0.0.20")], name="fw-01", aap=["0.0.0.0/0"])
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    out = capsys.readouterr().out
    assert (f"port fw-01 ({fw.id}) (compute:nova): AAP 0.0.0.0/0 covers the whole subnet 10.0.0.0/24; change the "
            "port's allowed_address_pairs to specific IPs and rerun") in out
    assert "net-a" in out and not h.journals()
    # an AAP CIDR smaller than the subnet keeps the occupied-range behaviour
    h.src.ports_[fw.id].allowed_address_pairs = [{"ip_address": "10.0.0.248/29"}]
    assert h.dhcp("--network", "net-a", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "10.0.0.247" in out and "inside allowed_address_pair 10.0.0.248/29 of port fw-01" in out
