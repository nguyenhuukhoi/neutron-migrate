"""dhcp-move apply: step order, journal discipline, agent cycling, verify, 409 replan, FAILED block."""

import json

import pytest
from conftest import two_agent_network
from openstack import exceptions

from neutron_migrate.dhcpmove import verify
from neutron_migrate.dhcpmove.inventory import expected_device_id
from neutron_migrate.neutron_ops import RESERVED_DHCP_PORT


def mutating_calls(cloud):
    return [c for c in cloud.calls if c[0] in ("update_fixed_ips", "remove_agent", "add_agent")]


def test_apply_order_update_remove_add_verify(h, capsys):
    t = two_agent_network(h)
    assert h.dhcp("--network", "net-a", "-y") == 0
    calls = h.src.calls
    names = [c[0] for c in mutating_calls(h.src)]
    assert names == ["update_fixed_ips", "remove_agent", "add_agent"] * 2
    # verify (get_port + hosting + reserved query) happens after add, before the next port's update
    i_add = calls.index(next(c for c in calls if c[0] == "add_agent"))
    i_upd2 = [i for i, c in enumerate(calls) if c[0] == "update_fixed_ips"][1]
    between = [c[0] for c in calls[i_add:i_upd2]]
    assert "get_port" in between and "hosting_agents" in between and "ports_of" in between
    p1, p2 = h.src.port(t["p1"].id), h.src.port(t["p2"].id)
    assert (p1.fixed_ips[0]["ip_address"], p2.fixed_ips[0]["ip_address"]) == ("10.0.0.254", "10.0.0.253")
    assert p1.device_id == expected_device_id("net1", t["net"].id) and p1.status == "ACTIVE"
    j = h.journal()
    assert j["status"] == "applied"
    assert [e["apply"]["step"] for e in j["ports"]] == ["applied", "applied"]
    out = capsys.readouterr().out
    assert "P1 fixed_ips 10.0.0.2 -> 10.0.0.254" in out and "P4 ACTIVE after" in out


def test_apply_writes_ip_updated_before_update_call(h):
    two_agent_network(h)
    seen = []
    orig = h.src.update_fixed_ips

    def spy(port_id, fixed_ips, revision):
        path = h.journals()[0]
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        entry = next(e for e in data["ports"] if e["port_id"] == port_id)
        seen.append(entry["apply"]["step"])
        return orig(port_id, fixed_ips, revision)

    h.src.update_fixed_ips = spy
    seen_remove = []
    orig_remove = h.src.remove_agent

    def spy_remove(agent_id, network_id):
        with open(h.journals()[0], encoding="utf-8") as fh:
            data = json.load(fh)
        seen_remove.append([e["apply"]["step"] for e in data["ports"]])
        return orig_remove(agent_id, network_id)

    h.src.remove_agent = spy_remove
    assert h.dhcp("--network", "net-a", "-y") == 0
    assert seen == ["ip_updated", "ip_updated"]
    # no journal write between the PUT and the remove: 'removed' is written only after the call
    assert seen_remove[0][0] == "ip_updated"


def test_apply_uses_if_revision(h):
    t = two_agent_network(h)
    h.src.ports_[t["p1"].id].revision_number = 17
    assert h.dhcp("--network", "net-a", "-y") == 0
    upd = [c for c in h.src.calls if c[0] == "update_fixed_ips" and c[1] == t["p1"].id]
    assert upd[0][3] == 17
    j = h.journal()
    e = next(x for x in j["ports"] if x["port_id"] == t["p1"].id)
    assert (e["revision_before"], e["revision_after"]) == (17, 18)


def test_apply_never_two_agents_same_network_concurrently(h):
    c = h.src
    t = two_agent_network(h)
    a3 = c.new_agent("net3")
    s = t["sub"]
    c.add_dhcp_port(t["net"], a3, [(s, "10.0.0.4")])
    assert h.dhcp("--network", "net-a", "-y") == 0
    removed: set[str] = set()
    for call in mutating_calls(c):
        if call[0] == "remove_agent":
            assert not removed, f"{call[1]} removed while {removed} still removed"
            removed.add(call[1])
        elif call[0] == "add_agent":
            removed.discard(call[1])
    assert not removed
    assert sum(1 for x in mutating_calls(c) if x[0] == "remove_agent") == 3


def test_pause_between_ports(h):
    two_agent_network(h)
    two_agent_network(h, name="net-b", cidr="10.1.0.0/24", segid=101)
    h.clock.sleeps.clear()
    assert h.dhcp("--network", "net-a", "--network", "net-b", "--pause", "7", "-y") == 0
    assert h.clock.sleeps.count(7.0) == 3  # 4 ports -> 3 pauses, none before the first
    # each pause happens only after the previous port reached 'applied'
    j = h.journal()
    assert all(e["apply"]["step"] == "applied" for e in j["ports"])


def test_add_409_same_agent_treated_as_success(h, capsys):
    t = two_agent_network(h)

    def scheduler_readds(cloud, agent_id, network_id):
        cloud.on_remove.clear()
        cloud.add_agent_binding(agent_id, network_id, adopt=False)  # bound, not yet adopted

    h.src.on_remove.append(scheduler_readds)
    assert h.dhcp("--network", "net-a", "-y") == 0
    out = capsys.readouterr().out
    assert "409: already re-added by the scheduler" in out
    assert h.src.port(t["p1"].id).device_id == expected_device_id("net1", t["net"].id)
    assert h.journal()["status"] == "applied"


def test_third_agent_adopts_reserved_port_fails_before_add(h, capsys):
    t = two_agent_network(h)
    assert t["p1"].fixed_ips
    a3 = h.src.new_agent("net3")

    def third_agent(cloud, agent_id, network_id):
        cloud.on_remove.clear()
        cloud.add_agent_binding(a3.id, network_id, adopt=True)

    h.src.on_remove.append(third_agent)
    assert h.dhcp("--network", "net-a", "-y") == 4
    out = capsys.readouterr().out
    assert "adopted by agent net3" in out
    assert not [c for c in h.src.calls if c[0] == "add_agent"]
    assert h.journal()["status"] == "apply_incomplete"

    # variant: third agent bound but has not adopted yet -> P3 refuses to add
    h2_t = two_agent_network(h, name="net-b", cidr="10.1.0.0/24", segid=101)

    def third_bound(cloud, agent_id, network_id):
        cloud.on_remove.clear()
        cloud.add_agent_binding(a3.id, network_id, adopt=False)

    h.src.on_remove.append(third_bound)
    h.src.calls.clear()
    assert h.dhcp("--network", "net-b", "-y") == 4
    out = capsys.readouterr().out
    assert "started hosting the network" in out and "not adding net1" in out
    assert not [c for c in h.src.calls if c[0] == "add_agent"]
    assert h.src.port(h2_t["p1"].id).device_id == RESERVED_DHCP_PORT


def test_verify_requires_device_id_host_status_fixed_ips_hosting_no_reserved(h):
    t = two_agent_network(h)
    c = h.src
    net = t["net"].id
    entry = {
        "network_id": net, "port_id": t["p1"].id,
        "agent": {"id": t["a1"].id, "host": "net1", "device_id": expected_device_id("net1", net)},
        "hosting_agents_before": sorted([t["a1"].id, t["a2"].id]),
    }
    target = [dict(f) for f in c.port(t["p1"].id).fixed_ips]
    bad, _ = verify.api_state(c, entry, target)
    assert bad == []
    p = c.ports_[t["p1"].id]
    checks = [
        ("device_id", lambda: setattr(p, "device_id", "dhcpX-other"), lambda: setattr(p, "device_id", entry["agent"]["device_id"])),
        ("binding_host_id", lambda: setattr(p, "binding_host_id", "other"), lambda: setattr(p, "binding_host_id", "net1")),
        ("status=DOWN", lambda: setattr(p, "status", "DOWN"), lambda: setattr(p, "status", "ACTIVE")),
        ("fixed_ips", lambda: p.fixed_ips[0].update(ip_address="10.0.0.99"), lambda: p.fixed_ips[0].update(ip_address=target[0]["ip_address"])),
        ("not hosting", lambda: c.bindings[net].remove(t["a1"].id), lambda: c.bindings[net].append(t["a1"].id)),
        ("reserved_dhcp_port present", lambda: c.add_port(t["net"], [], owner="network:dhcp", device_id=RESERVED_DHCP_PORT, port_id="rsv"),
         lambda: c.ports_.pop("rsv")),
    ]
    for word, breaker, fixer in checks:
        breaker()
        bad, _ = verify.api_state(c, entry, target)
        assert any(word in b for b in bad), (word, bad)
        fixer()
        assert verify.api_state(c, entry, target)[0] == []
    # extra agent in the hosting set is not 'applied' either
    a3 = c.new_agent("net3")
    c.bindings[net].append(a3.id)
    assert any("hosting agents differ" in b for b in verify.api_state(c, entry, target)[0])


def test_verify_timeout_marks_error_exit_4(h, capsys):
    t = two_agent_network(h)
    h.src.auto_adopt = False
    assert h.dhcp("--network", "net-a", "-y", "--agent-timeout", "10") == 4
    out = capsys.readouterr().out
    assert "verify timeout after 10s" in out
    j = h.journal()
    e = next(x for x in j["ports"] if x["port_id"] == t["p1"].id)
    assert j["status"] == "apply_incomplete"
    assert e["apply"]["step"] == "added" and "verify timeout" in e["apply"]["error"]


def test_verify_cmd_template_and_failure(h, capsys):
    t = two_agent_network(h)
    tpl = "ssh {host} sudo ip netns exec qdhcp-{network_id} ip -br addr show | grep -wq {ip} && echo {port_id} {ips} | awk '{print $1}'"
    h.cmd_rc = 1
    assert h.dhcp("--network", "net-a", "-y", "--verify-cmd", tpl, "--verify-timeout", "9") == 4
    cmd, timeout = h.cmds[0]
    assert timeout == 9
    net = t["net"].id
    assert cmd == (f"ssh net1 sudo ip netns exec qdhcp-{net} ip -br addr show | grep -wq 10.0.0.254 && "
                   f"echo {t['p1'].id} 10.0.0.254 | awk '{{print $1}}'")
    e = h.journal()["ports"][0]
    assert e["apply"]["step"] == "applied_api_only" and e["apply"]["verify_cmd_rc"] == 1
    assert "--verify-cmd exited 1" in capsys.readouterr().out
    # rerun same command with a passing check: resumes at P4 without touching the port again
    h.cmd_rc = 0
    h.src.calls.clear()
    assert h.dhcp("--network", "net-a", "-y", "--verify-cmd", tpl, "--verify-timeout", "9") == 0
    first_port_calls = [c for c in mutating_calls(h.src) if c[1] in (t["p1"].id, t["a1"].id)]
    assert first_port_calls == []
    assert [e["apply"]["step"] for e in h.journal()["ports"]] == ["applied", "applied"]


def test_gap_seconds_recorded(h, capsys):
    two_agent_network(h)
    h.src.active_delay_polls = 3
    assert h.dhcp("--network", "net-a", "-y", "--pause", "0") == 0
    from neutron_migrate.journal import parse_iso

    for e in h.journal()["ports"]:
        st = e["apply"]
        assert st["gap_seconds"] and st["gap_seconds"] > 0
        assert st["gap_seconds"] == pytest.approx(parse_iso(st["active_at"]) - parse_iso(st["removed_at"]), abs=0.01)
    assert "DHCP gap on net1:" in capsys.readouterr().out


def test_conflict_409_replans_once_then_fails(h, capsys):
    t = two_agent_network(h)
    c = h.src
    orig = c.update_fixed_ips
    state = {"steal": 1, "t": t}

    def stealing_update(port_id, fixed_ips, revision):
        if state["steal"] > 0:
            state["steal"] -= 1
            tt = state["t"]
            c.add_port(tt["net"], [(tt["sub"], fixed_ips[0]["ip_address"])], name="p-steal")
        return orig(port_id, fixed_ips, revision)

    c.update_fixed_ips = stealing_update
    assert h.dhcp("--network", "net-a", "-y") == 0
    out = capsys.readouterr().out
    assert "CONFLICT" in out and "replanning once" in out
    # net1 first wanted .254 (stolen) -> replanned; net2 keeps clear of it
    ips = {c.port(t["p1"].id).fixed_ips[0]["ip_address"], c.port(t["p2"].id).fixed_ips[0]["ip_address"]}
    assert "10.0.0.254" not in ips and len(ips) == 2

    # always stolen -> replan also fails -> FAILED, exit 4
    t2 = two_agent_network(h, name="net-b", cidr="10.1.0.0/24", segid=101)
    state["steal"] = 99
    state["t"] = t2
    assert h.dhcp("--network", "net-b", "-y") == 4
    out = capsys.readouterr().out
    assert "replan also failed" in out
    assert c.port(t2["p1"].id).fixed_ips[0]["ip_address"] == "10.1.0.2"


def test_failed_block_fields(h, capsys):
    t = two_agent_network(h)
    orig = h.src.remove_agent
    calls = {"n": 0}

    def boom(agent_id, network_id):
        calls["n"] += 1
        if calls["n"] == 2:
            raise exceptions.HttpException(message="500 Internal Server Error")
        return orig(agent_id, network_id)

    h.src.remove_agent = boom
    argv = ("--network", "net-a", "-y")
    assert h.dhcp(*argv) == 4
    out = capsys.readouterr().out
    block = out[out.index("FAILED at port 2/2"):]
    assert f"network=net-a ({t['net'].id})" in block
    assert f"port={t['p2'].id}" in block and "agent=net2" in block
    assert "step        : ip_updated (fixed_ips already 10.0.0.253 in DB; dnsmasq on net2 still serves 10.0.0.3)  <- RERUN NOW" in block
    assert "change      : 10.0.0.3 -> 10.0.0.253" in block
    assert "reason      : HttpException" in block
    assert "applied     : 1 port" in block and f"{t['p1'].id}  net1  10.0.0.2 -> 10.0.0.254  (ACTIVE)" in block
    assert "not applied : 0 ports" in block
    assert "journal     : " + h.journals()[0] in block
    assert "continue    : neutron-migrate dhcp-move --journal-dir" in block and "--network net-a -y" in block
    assert "rollback    : neutron-migrate dhcp-move --rollback" in block
    # rerunning the exact command finishes the job
    h.src.remove_agent = orig
    assert h.dhcp(*argv) == 0
    assert "RESUMING journal" in capsys.readouterr().out
    assert h.src.port(t["p2"].id).device_id == expected_device_id("net2", t["net"].id)
