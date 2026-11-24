"""dhcp-move tests added after the code review of 2026-11-20 (F2, F6, F7, F9, F10, F12, F13 + missing cases)."""

from conftest import two_agent_network
from test_dhcpmove_resume_rollback import crash_once

from neutron_migrate.dhcpmove.inventory import expected_device_id
from neutron_migrate.neutron_ops import RESERVED_DHCP_PORT


def muts(cloud):
    return [c for c in cloud.calls if c[0] in ("update_fixed_ips", "remove_agent", "add_agent")]


def test_p2_down_timeout_warns_and_adds(h, capsys):
    t = two_agent_network(h)
    h.src.down_on_remove = False  # port stays ACTIVE after remove
    assert h.dhcp("--network", "net-a", "-y", "--pause", "0", "--down-timeout", "6") == 0
    out = capsys.readouterr().out
    assert out.count("WARN P2 port still ACTIVE after --down-timeout 6s") == 2
    assert [c[0] for c in muts(h.src)] == ["update_fixed_ips", "remove_agent", "add_agent"] * 2
    assert h.clock.sleeps.count(2.0) >= 3  # polled every 2 s until the 6 s deadline
    e = h.journal()["ports"][0]
    assert e["apply"]["step"] == "applied" and e["apply"]["gap_seconds"] >= 6
    assert h.src.port(t["p1"].id).device_id == expected_device_id("net1", t["net"].id)


def test_ctrl_c_in_pause_is_failed_exit_4(h, capsys):
    t = two_agent_network(h)
    real_sleep = h.rt.sleep

    def sleep(s):
        if s == 7:
            raise KeyboardInterrupt()
        real_sleep(s)

    h.rt.sleep = sleep
    assert h.dhcp("--network", "net-a", "-y", "--pause", "7") == 4
    out = capsys.readouterr().out
    assert "FAILED at port 2/2" in out and "interrupted (Ctrl-C) during --pause" in out
    j = h.journal()
    assert j["status"] == "apply_incomplete"
    assert [e["apply"]["step"] for e in j["ports"]] == ["applied", "pending"]
    h.rt.sleep = real_sleep
    assert h.dhcp("--network", "net-a", "-y", "--pause", "7") == 0
    assert h.src.port(t["p2"].id).fixed_ips[0]["ip_address"] == "10.0.0.253"


def test_rollback_from_apply_incomplete_at_removed_and_added(h, capsys):
    # crash after remove (journal 'removed', port reserved) -> rollback updates the reserved port and adds back
    t = two_agent_network(h)
    crash_once(h.src, "add_agent", before=True)
    assert h.dhcp("--network", "net-a", "-y") == 4
    assert h.src.port(t["p1"].id).device_id == RESERVED_DHCP_PORT
    h.src.calls.clear()
    assert h.dhcp("--rollback", h.journals()[0], "-y") == 0
    assert [c[0] for c in muts(h.src)] == ["update_fixed_ips", "add_agent"]
    p1 = h.src.port(t["p1"].id)
    assert p1.fixed_ips[0]["ip_address"] == "10.0.0.2" and p1.device_id == expected_device_id("net1", t["net"].id)
    assert h.journal()["status"] == "rolled_back"

    # crash after add (journal still 'removed', port already adopted) -> normal rollback cycle
    t2 = two_agent_network(h, name="net-b", cidr="10.1.0.0/24", segid=101)
    crash_once(h.src, "add_agent", before=False)
    assert h.dhcp("--network", "net-b", "-y") == 4
    path = next(p for p in h.journals() if "apply_incomplete" in open(p, encoding="utf-8").read())
    h.src.calls.clear()
    assert h.dhcp("--rollback", path, "-y") == 0
    assert [c[0] for c in muts(h.src)] == ["update_fixed_ips", "remove_agent", "add_agent"]
    assert h.src.port(t2["p1"].id).fixed_ips[0]["ip_address"] == "10.1.0.2"


def test_rollback_unsent_put_restored_without_cycle(h, capsys):
    t = two_agent_network(h)
    crash_once(h.src, "update_fixed_ips", before=True)  # journal ip_updated, PUT never sent
    assert h.dhcp("--network", "net-a", "-y") == 4
    path = h.journals()[0]
    capsys.readouterr()
    assert h.dhcp("--rollback", path, "--dry-run") == 0
    row = next(x for x in capsys.readouterr().out.splitlines() if t["p1"].id in x and "net1" in x)
    assert "(no change)" in row and "10.0.0.2" in row
    h.src.calls.clear()
    assert h.dhcp("--rollback", path, "-y") == 0
    assert "RESTORED without agent cycle" in capsys.readouterr().out
    assert muts(h.src) == []
    e = h.journal()["ports"][0]
    assert e["rollback"]["step"] == "restored" and h.journal()["status"] == "rolled_back"


def test_verify_timeout_after_409_add_suggests_manual_cycle(h, capsys):
    t = two_agent_network(h)
    h.src.auto_adopt = False

    def scheduler_readds(cloud, agent_id, network_id):
        cloud.on_remove.clear()
        cloud.add_agent_binding(agent_id, network_id, adopt=False)

    h.src.on_remove.append(scheduler_readds)
    assert h.dhcp("--network", "net-a", "-y", "--agent-timeout", "6") == 4
    out = capsys.readouterr().out
    assert "409: already re-added by the scheduler" in out and "verify timeout after 6s" in out
    assert (f"manual      : openstack network agent remove network --dhcp {t['a1'].id} {t['net'].id} && "
            f"openstack network agent add network --dhcp {t['a1'].id} {t['net'].id}") in out
    assert h.journal()["ports"][0]["apply"]["add_409"] is True


def test_preflight_refuses_agents_sharing_short_hostname(h, capsys):
    two_agent_network(h)
    h.src.new_agent("net1.other-domain.example")
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    assert "share the short hostname 'net1'" in capsys.readouterr().out


def test_heartbeat_max_age_option(h, capsys):
    t = two_agent_network(h)
    from neutron_migrate.journal import iso

    h.src.agents_[t["a2"].id].heartbeat_at = iso(h.clock.time() - 100).replace("T", " ")[:19]
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    assert "> --heartbeat-max-age 75s" in capsys.readouterr().out
    assert h.dhcp("--network", "net-a", "--dry-run", "--heartbeat-max-age", "300") == 0


def test_plan_table_printed_when_nothing_changes(h, capsys):
    two_agent_network(h, vm_last=True)
    assert h.dhcp("--network", "net-a", "-y") == 0
    capsys.readouterr()
    assert h.dhcp("--network", "net-a", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "WHY NOT LAST IP" in out and "PLAN: 0 ports to change, 2 skipped" in out
    assert "10.0.0.254: used by port vm-web-01 (compute:nova)" in out
    assert out.index("PLAN") < out.index("No IP changes planned")


def test_port_with_ips_on_two_v4_subnets(h, capsys):
    c = h.src
    a1 = c.new_agent("net1")
    net = c.add_network("dual")
    s1 = c.add_subnet(net, "10.0.0.0/24", name="s-one")
    s2 = c.add_subnet(net, "10.0.1.0/24", name="s-two", gateway="10.0.1.254")
    p = c.add_dhcp_port(net, a1, [(s1, "10.0.0.2"), (s2, "10.0.1.2")])
    assert h.dhcp("--network", "dual", "-y") == 0
    out = capsys.readouterr().out
    assert "10.0.1.254: gateway" in out
    upd = [x for x in c.calls if x[0] == "update_fixed_ips"]
    assert len(upd) == 1  # one PUT with both subnets
    assert sorted(f["ip_address"] for f in c.port(p.id).fixed_ips) == ["10.0.0.254", "10.0.1.253"]
    assert [x[0] for x in muts(c)].count("remove_agent") == 1


def test_exclude_option_changes_plan(h, capsys):
    t = two_agent_network(h)
    assert h.dhcp("--network", "net-a", "--exclude", "10.0.0.250-10.0.0.254", "--exclude", "10.0.0.249",
                  "-y") == 0
    out = capsys.readouterr().out
    assert "10.0.0.254: excluded by --exclude" in out
    assert h.src.port(t["p1"].id).fixed_ips[0]["ip_address"] == "10.0.0.248"
    assert h.src.port(t["p2"].id).fixed_ips[0]["ip_address"] == "10.0.0.247"
    assert h.journal()["selection"]["exclude"] == ["10.0.0.249", "10.0.0.250-10.0.0.254"]


def test_err_text_has_class_name_once():
    import requests
    from openstack import exceptions

    from neutron_migrate.common import err_text

    r = requests.Response()
    r.status_code = 409
    r._content = b'{"NeutronError": {"message": "IP address 10.0.0.254 already allocated"}}'
    r.headers["content-type"] = "application/json"
    r.url = "http://neutron:9696/v2.0/ports/p"
    try:
        exceptions.raise_from_response(r)
    except exceptions.ConflictException as exc:
        text = err_text(exc)
    assert text.startswith("ConflictException: ") and "ConflictException: ConflictException" not in text
    assert err_text(ValueError("bad")) == "ValueError: bad"


def test_resume_gap_not_measured_from_old_removed_at(h, capsys):
    """Lab COSM-2: a rerun that only verifies must not report now - old removed_at as a DHCP gap."""
    two_agent_network(h)
    crash_once(h.src, "add_agent", before=False)  # added + adopted, journal still 'removed'
    assert h.dhcp("--network", "net-a", "-y") == 4
    h.clock.t += 300  # operator reruns 5 minutes later (agents keep heartbeating)
    capsys.readouterr()
    assert h.dhcp("--network", "net-a", "-y", "--pause", "0", "--heartbeat-max-age", "3600") == 0
    out = capsys.readouterr().out
    assert "DHCP gap on net1 not measured: agent removed in an earlier run" in out
    assert "300." not in out
    ports = h.journal()["ports"]
    assert ports[0]["apply"]["gap_seconds"] is None
    assert ports[1]["apply"]["gap_seconds"] is not None  # second port fully cycled in this run
