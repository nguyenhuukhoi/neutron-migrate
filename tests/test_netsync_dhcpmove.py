"""net-sync relocates source DHCP ports before it creates anything (DESIGN-NETSYNC-DHCPMOVE)."""

import ipaddress
import json
import os

import pytest
from openstack import exceptions

from test_netsync import created_calls, crash, dest_meta

SRC_WRITES = ("update_fixed_ips", "remove_agent", "add_agent")
DST_WRITES = ("create_network", "create_subnet", "set_tags", "update_subnet_pools", "delete_network",
              "delete_subnet", "update_quota")


def low_dhcp_net(h, n_agents=2, name="vlan100-net", cidr="10.100.0.0/24", segid=100):
    """VLAN network whose DHCP ports still sit at .2, .3, ... (one port per agent)."""
    c = h.src
    agents = []
    for i in range(n_agents):
        host = f"net{i + 1}"
        agents.append(next((a for a in c.agents_.values() if a.host == host), None) or c.new_agent(host))
    net = c.add_network(name, segid=segid)
    n = ipaddress.ip_network(cidr)
    sub = c.add_subnet(net, cidr, name=f"sub-{name}", pools=[{"start": str(n[2]), "end": str(n[200])}])
    ports = [c.add_dhcp_port(net, a, [(sub, str(n[2 + i]))]) for i, a in enumerate(agents)]
    return net, sub, ports


def dhcp_ips(h, net):
    return sorted((f["ip_address"] for p in h.src.ports_.values()
                   if p.network_id == net.id and p.device_owner == "network:dhcp" for f in p.fixed_ips),
                  key=lambda ip: int(ipaddress.ip_address(ip)))


def writes(cloud, names):
    return [c for c in cloud.calls if c[0] in names]


def dest_metadata_ips(h):
    return sorted(f["ip_address"] for p in h.dst.ports_.values() if p.device_owner == "network:distributed"
                  for f in p.fixed_ips)


# ----------------------------------------------------------------------------- U1, U5
@pytest.mark.parametrize("n_agents", [1, 2, 3])
def test_relocates_every_agent_port_then_creates_with_first_metadata_ip(h, capsys, n_agents):
    net, sub, _ = low_dhcp_net(h, n_agents)
    assert h.sync("--network", "vlan100-net", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "DHCP-MOVE PLAN" in out and f"DHCP-MOVE: {n_agents} ports to change" in out
    # predicted: DHCP ports at the top, so the metadata IP is the rule's first choice
    assert "[10.100.0.4]" in out
    assert not writes(h.src, SRC_WRITES) and not writes(h.dst, DST_WRITES)  # U5: dry-run writes nothing

    assert h.sync("--network", "vlan100-net", "--pause", "0", "-y") == 0
    assert dhcp_ips(h, net) == [f"10.100.0.{254 - i}" for i in range(n_agents)][::-1]
    assert dest_metadata_ips(h) == ["10.100.0.4"]
    master = h.journal("net-sync")
    assert master["phase"] == "done" and master["status"] == "applied"
    child = json.load(open(master["dhcp_move_journal"], encoding="utf-8"))
    assert child["status"] == "applied" and os.path.samefile(child["owner"], h.journals("net-sync")[0])
    # rerun: everything matches, nothing written
    h.src.calls.clear()
    h.dst.calls.clear()
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert not writes(h.src, SRC_WRITES) and not created_calls(h, "create_network")


def test_already_relocated_network_creates_without_child_journal(h):
    from test_netsync import src_net

    src_net(h)  # DHCP ports already at .254/.253
    assert h.sync("--network", "vlan100-net", "-y") == 0
    assert not writes(h.src, ("update_fixed_ips",))
    assert h.journal("net-sync")["dhcp_move_journal"] is None
    assert not h.journals("dhcp-move")


# ----------------------------------------------------------------------------- U2, D2
def test_existing_dest_network_skipped_entirely(h, capsys):
    net, sub, _ = low_dhcp_net(h)
    d = h.dst.add_network("vlan100-net", segid=100)
    ds = h.dst.add_subnet(d, "10.100.0.0/24", pools=[{"start": "10.100.0.8", "end": "10.100.0.8"}])
    dest_meta(h, d, ds, "10.100.0.8")
    assert h.sync("--network", "vlan100-net", "-y") == 0
    out = capsys.readouterr().out
    assert "exists on dest: metadata 10.100.0.8, pool [10.100.0.8]; skipped" in out
    assert "rule wants" not in out and "existing dest pool has" not in out
    assert not writes(h.src, SRC_WRITES)  # no relocation for a skipped network
    assert dhcp_ips(h, net) == ["10.100.0.2", "10.100.0.3"]
    assert not created_calls(h, "create_subnet")


def test_resume_does_not_relocate_a_skipped_network(h, capsys):
    """Lab 2026-12-18: on resume, match returns 'resume' for a journaled skip entry (its dest id is
    known); the DHCP step must still leave that network alone, also when no child journal exists yet."""
    net9, _, _ = low_dhcp_net(h, name="v109", cidr="10.109.0.0/24", segid=109)
    net8, _, _ = low_dhcp_net(h, name="v108", cidr="10.108.0.0/24", segid=108)
    d = h.dst.add_network("v108", segid=108)
    ds = h.dst.add_subnet(d, "10.108.0.0/24", pools=[{"start": "10.108.0.8", "end": "10.108.0.8"}])
    dest_meta(h, d, ds, "10.108.0.8")
    crash(h.src, "update_fixed_ips", after=False)  # dies on the very first PUT
    args = ("--network", "v109", "--network", "v108", "--pause", "0", "-y")
    assert h.sync(*args) == 4
    path = h.journals("net-sync")[0]
    data = json.load(open(path, encoding="utf-8"))
    data["dhcp_move_journal"] = None  # and no child recorded: the plan is rebuilt from scratch
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    for c in h.journals("dhcp-move"):
        os.remove(c)
    capsys.readouterr()
    assert h.sync(*args) == 0
    out = capsys.readouterr().out
    plan = out[out.index("DHCP-MOVE PLAN"):out.index("DHCP-MOVE:")]
    assert "v108" not in plan and "DHCP-MOVE: 2 ports to change" in out
    assert dhcp_ips(h, net8) == ["10.108.0.2", "10.108.0.3"]
    assert dhcp_ips(h, net9) == ["10.109.0.253", "10.109.0.254"]


@pytest.mark.parametrize("taken_by", ["dhcp", "vm", "aap", "gateway"])
def test_existing_dest_metadata_ip_alive_on_source_stops(h, capsys, taken_by):
    """Lab round 3: dest metadata .2 = live source DHCP port .2 on the same VLAN -> ERROR, nothing changed."""
    net, sub, _ = low_dhcp_net(h)  # source DHCP ports at .2 and .3
    other, _, _ = low_dhcp_net(h, name="v101", cidr="10.101.0.0/24", segid=101)  # would be created
    ip = {"dhcp": "10.100.0.2", "vm": "10.100.0.50", "aap": "10.100.0.60", "gateway": "10.100.0.1"}[taken_by]
    if taken_by == "vm":
        h.src.add_port(net, [(sub, ip)], name="vm-web")
    if taken_by == "aap":
        p = h.src.add_port(net, [(sub, "10.100.0.61")], name="vm-lb")
        p.allowed_address_pairs = [{"ip_address": ip}]
    d = h.dst.add_network("vlan100-net", segid=100)
    ds = h.dst.add_subnet(d, "10.100.0.0/24", gateway=None if taken_by == "gateway" else "10.100.0.1",
                          pools=[{"start": ip, "end": ip}] if taken_by != "gateway"
                          else [{"start": "10.100.0.9", "end": "10.100.0.9"}])
    dest_meta(h, d, ds, ip)
    assert h.sync("--network", "vlan100-net", "--network", "v101", "-y") == 3
    out = capsys.readouterr().out
    assert f"existing dest metadata IP conflicts with the source: {ip}" in out
    assert "nothing changed" in out
    assert not writes(h.src, SRC_WRITES) and not writes(h.dst, DST_WRITES)


# ----------------------------------------------------------------------------- U3, U4
def test_vlan_match_cidr_mismatch_is_error_nothing_changed(h):
    low_dhcp_net(h)
    d = h.dst.add_network("other", segid=100)
    h.dst.add_subnet(d, "10.200.0.0/24")
    assert h.sync("--network", "vlan100-net", "-y") == 3
    assert not writes(h.src, SRC_WRITES) and not created_calls(h, "create_network")


def test_dead_dhcp_agent_is_error_nothing_changed(h, capsys):
    net, _, ports = low_dhcp_net(h)
    agent = next(a for a in h.src.agents_.values() if a.host == "net2")
    agent.alive = False
    assert h.sync("--network", "vlan100-net", "-y") == 3
    assert "nothing changed" in capsys.readouterr().out
    assert not writes(h.src, SRC_WRITES) and not writes(h.dst, DST_WRITES)
    assert not h.journals("net-sync") and not h.journals("dhcp-move")


def test_non_vlan_networks_skipped_vlan_still_synced(h, capsys):
    low_dhcp_net(h)
    vx = h.src.add_network("tenant-vx", network_type="vxlan", segid=500)
    h.src.add_subnet(vx, "10.50.0.0/24")
    assert h.sync("--network", "vlan100-net", "--network", "tenant-vx", "--pause", "0", "-y") == 0
    out = capsys.readouterr().out
    assert "network type vxlan: skipped (net-sync handles vlan only)" in out
    assert len(created_calls(h, "create_network")) == 1


# ----------------------------------------------------------------------------- U6
def test_crash_during_relocation_rerun_same_command_finishes(h, capsys):
    net, _, _ = low_dhcp_net(h, 3)
    crash(h.src, "update_fixed_ips")  # the first port's PUT lands, then the process dies
    args = ("--network", "vlan100-net", "--pause", "0", "-y")
    assert h.sync(*args) == 4
    assert not created_calls(h, "create_network")
    master = h.journal("net-sync")
    assert master["phase"] == "dhcp_move" and master["dhcp_move_journal"]
    capsys.readouterr()
    assert h.sync(*args) == 0
    assert "RESUMING" in capsys.readouterr().out
    assert dhcp_ips(h, net) == ["10.100.0.252", "10.100.0.253", "10.100.0.254"]
    assert dest_metadata_ips(h) == ["10.100.0.4"]
    assert len(created_calls(h, "create_network")) == 1


def test_crash_after_relocation_rerun_creates_without_moving_again(h):
    net, _, _ = low_dhcp_net(h)
    crash(h.dst, "create_network", after=False)
    args = ("--network", "vlan100-net", "--pause", "0", "-y")
    assert h.sync(*args) == 4
    assert h.journal("net-sync")["phase"] == "create"
    h.src.calls.clear()
    assert h.sync(*args) == 0
    assert not writes(h.src, ("update_fixed_ips",))
    assert dest_metadata_ips(h) == ["10.100.0.4"]


def test_orphan_child_journal_is_adopted(h):
    """Crash after the child journal was written but before the master recorded its path."""
    net, _, _ = low_dhcp_net(h)
    crash(h.src, "update_fixed_ips", after=False)
    args = ("--network", "vlan100-net", "--pause", "0", "-y")
    assert h.sync(*args) == 4
    path = h.journals("net-sync")[0]
    data = json.load(open(path, encoding="utf-8"))
    data["dhcp_move_journal"] = None
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    assert h.sync(*args) == 0
    assert len(h.journals("dhcp-move")) == 1
    assert dhcp_ips(h, net) == ["10.100.0.253", "10.100.0.254"]


# ----------------------------------------------------------------------------- U8
def test_rollback_dest_first_then_source(h, capsys):
    net, _, _ = low_dhcp_net(h)
    assert h.sync("--network", "vlan100-net", "--pause", "0", "-y") == 0
    h.src.calls.clear()
    h.dst.calls.clear()
    assert h.sync("--rollback", h.journals("net-sync")[0], "--pause", "0", "-y") == 0
    assert not h.dst.networks_ or not [n for n in h.dst.networks_.values() if n.name == "vlan100-net"]
    assert dhcp_ips(h, net) == ["10.100.0.2", "10.100.0.3"]
    out = capsys.readouterr().out
    assert out.index("ROLLED BACK: journal") < out.index("source DHCP relocation: rolling back")


def test_rollback_refused_on_dest_keeps_source(h):
    net, _, _ = low_dhcp_net(h)
    assert h.sync("--network", "vlan100-net", "--pause", "0", "-y") == 0
    d = next(n for n in h.dst.networks_.values() if n.name == "vlan100-net")
    h.dst.add_port(d, name="vm-on-dest")  # dest network in use: rollback refused
    assert h.sync("--rollback", h.journals("net-sync")[0], "-y") == 3
    assert dhcp_ips(h, net) == ["10.100.0.253", "10.100.0.254"]


# ----------------------------------------------------------------------------- U9
def test_auto_quota_failure_leaves_source_untouched(h, monkeypatch):
    net, _, _ = low_dhcp_net(h)
    h.dst.quotas["p-admin"] = {r: {"limit": 0, "used": 0, "reserved": 0} for r in ("network", "subnet", "port")}

    def refuse(*a, **kw):
        raise exceptions.ForbiddenException(message="403 quota")

    monkeypatch.setattr(h.dst, "update_quota", refuse)
    assert h.sync("--network", "vlan100-net", "--auto-quota", "-y") != 0
    assert not writes(h.src, SRC_WRITES)
    assert dhcp_ips(h, net) == ["10.100.0.2", "10.100.0.3"]


# ----------------------------------------------------------------------------- U10
def test_standalone_dhcp_move_refuses_incomplete_child(h, capsys):
    low_dhcp_net(h)
    crash(h.src, "update_fixed_ips")
    assert h.sync("--network", "vlan100-net", "--pause", "0", "-y") == 4
    capsys.readouterr()
    assert h.dhcp("--network", "vlan100-net", "-y") == 3
    assert "rerun the net-sync command of" in capsys.readouterr().out
