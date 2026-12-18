"""dhcp-move: resume (rerun = continue), lock, rollback, journal properties."""

import json
import os

import pytest
from conftest import SRC_PASSWORD, two_agent_network

from neutron_migrate import journal as jmod
from neutron_migrate.dhcpmove.inventory import expected_device_id
from neutron_migrate.neutron_ops import RESERVED_DHCP_PORT


def crash_once(cloud, method, before=True):
    """Make ``cloud.<method>`` raise KeyboardInterrupt once (before or after doing its work)."""
    orig = getattr(cloud, method)
    state = {"armed": True}

    def wrapper(*a, **kw):
        if state["armed"]:
            state["armed"] = False
            if before:
                raise KeyboardInterrupt()
            orig(*a, **kw)
            raise KeyboardInterrupt()
        return orig(*a, **kw)

    setattr(cloud, method, wrapper)


@pytest.mark.parametrize("method,before,expect_step,expect_next", [
    ("update_fixed_ips", True, "ip_updated", "P1"),     # crash before the PUT reached Neutron
    ("remove_agent", True, "ip_updated", "P2"),         # DB updated, dnsmasq still old -> RERUN NOW
    ("add_agent", True, "removed", "P3"),               # port reserved, agent not re-added
    ("add_agent", False, "removed", "P4"),              # added + adopted, journal not yet 'added'
])
def test_resume_same_selection_continues_from_each_step(h, capsys, method, before, expect_step, expect_next):
    t = two_agent_network(h)
    crash_once(h.src, method, before)
    assert h.dhcp("--network", "net-a", "-y") == 4
    j = h.journal()
    e = j["ports"][0]
    assert j["status"] == "apply_incomplete" and e["apply"]["step"] == expect_step
    capsys.readouterr()
    h.src.calls.clear()
    assert h.dhcp("--network", "net-a", "-y") == 0
    out = capsys.readouterr().out
    assert "RESUMING journal" in out
    first = [c[0] for c in h.src.calls if c[0] in ("update_fixed_ips", "remove_agent", "add_agent")
             and t["a1"].id in c or (c[0] == "update_fixed_ips" and c[1] == t["p1"].id)]
    expected = {"P1": ["update_fixed_ips", "remove_agent", "add_agent"], "P2": ["remove_agent", "add_agent"],
                "P3": ["add_agent"], "P4": []}[expect_next]
    assert first == expected
    assert len(h.journals()) == 1
    j = h.journal()
    assert j["status"] == "applied" and all(x["apply"]["step"] == "applied" for x in j["ports"])
    p1 = h.src.port(t["p1"].id)
    assert p1.fixed_ips[0]["ip_address"] == "10.0.0.254" and p1.device_id == expected_device_id("net1", t["net"].id)


def test_resume_refuses_other_selection_same_network(h, capsys):
    two_agent_network(h)
    crash_once(h.src, "remove_agent")
    assert h.dhcp("--network", "net-a", "-y") == 4
    capsys.readouterr()
    assert h.dhcp("--network", "net-a", "--exclude", "10.0.0.250", "-y") == 3
    out = capsys.readouterr().out
    assert "incomplete journal touches the same network" in out
    assert h.dhcp("--network", "net-a", "--no-resume", "-y") == 2  # option removed (review F8)
    assert len(h.journals()) == 1


def test_resume_detects_adoption_by_other_agent(h, capsys):
    t = two_agent_network(h)
    crash_once(h.src, "add_agent")
    assert h.dhcp("--network", "net-a", "-y") == 4
    assert h.src.port(t["p1"].id).device_id == RESERVED_DHCP_PORT
    a3 = h.src.new_agent("net3")
    h.src.add_agent_binding(a3.id, t["net"].id, adopt=True)
    capsys.readouterr()
    assert h.dhcp("--network", "net-a", "-y") == 4
    out = capsys.readouterr().out
    assert "adopted by agent net3" in out
    assert "openstack network agent remove network --dhcp" in out


def test_lock_prevents_concurrent_run(h, capsys):
    two_agent_network(h)
    os.makedirs(h.journal_dir, exist_ok=True)
    lock = os.path.join(h.journal_dir, ".lock")
    with open(lock, "w") as fh:
        fh.write(str(os.getpid()))  # a live process
    assert h.dhcp("--network", "net-a", "-y") == 2
    assert "holds" in capsys.readouterr().out
    assert not h.journals()
    os.unlink(lock)
    if os.name == "posix":  # dead PID -> stale lock is taken over
        with open(lock, "w") as fh:
            fh.write("999999")
        assert h.dhcp("--network", "net-a", "-y") == 0
    with jmod.Lock(h.journal_dir):
        with pytest.raises(Exception):
            jmod.Lock(h.journal_dir).acquire()
    assert not os.path.exists(lock)


def test_resume_selection_includes_cloud_identity(h, capsys):
    two_agent_network(h)
    crash_once(h.src, "remove_agent")
    assert h.dhcp("--network", "net-a", "-y") == 4
    sel = h.journal()["selection"]
    assert sel["auth_url"] == "https://src.example:5000"
    assert sel["cred_project_id"] == "p-admin"
    assert set(sel) >= {"project_ids", "network_ids", "exclude"}
    # same command, other credential project -> not the same transaction -> refused, not resumed
    h.src.project_id = "p-other"
    capsys.readouterr()
    assert h.dhcp("--network", "net-a", "-y") == 3
    assert "RESUMING" not in capsys.readouterr().out


def test_rollback_refuses_address_pair_claiming_old_ip(h, capsys):
    t = two_agent_network(h)
    assert h.dhcp("--network", "net-a", "-y") == 0
    h.src.add_port(t["net"], [], aap=["10.0.0.2/32"])
    assert h.dhcp("--rollback", h.journals()[0], "--dry-run") == 3
    assert "rollback target 10.0.0.2 is now claimed by port" in capsys.readouterr().out


def test_rollback_reverse_order_and_cycles_agent(h, capsys):
    t = two_agent_network(h)
    assert h.dhcp("--network", "net-a", "-y") == 0
    path = h.journals()[0]
    h.src.calls.clear()
    assert h.dhcp("--rollback", path, "-y") == 0
    muts = [c for c in h.src.calls if c[0] in ("update_fixed_ips", "remove_agent", "add_agent")]
    assert [c[0] for c in muts] == ["update_fixed_ips", "remove_agent", "add_agent"] * 2
    assert muts[0][1] == t["p2"].id and muts[3][1] == t["p1"].id  # reverse order
    assert h.src.port(t["p1"].id).fixed_ips[0]["ip_address"] == "10.0.0.2"
    assert h.src.port(t["p2"].id).fixed_ips[0]["ip_address"] == "10.0.0.3"
    j = h.journal()
    assert j["status"] == "rolled_back"
    assert [e["rollback"]["step"] for e in j["ports"]] == ["restored", "restored"]
    assert any(x["step"] == "rb_ip_updated" for x in j["ports"][0]["history"])
    # rerun of the rollback: nothing left to do
    assert h.dhcp("--rollback", path, "-y") == 0
    assert "already restored" in capsys.readouterr().out


def test_rollback_preview_uses_live_current_ip(h, capsys):
    t = two_agent_network(h)
    crash_once(h.src, "update_fixed_ips")  # port 1 never changed, journal says ip_updated
    assert h.dhcp("--network", "net-a", "-y") == 4
    capsys.readouterr()
    assert h.dhcp("--rollback", h.journals()[0], "--dry-run") == 0
    out = capsys.readouterr().out
    row = next(line for line in out.splitlines() if t["p1"].id in line and "net1" in line)
    assert "10.0.0.2" in row.split()[5]  # CURRENT IP column = live value, not the journal 'after'
    assert "ip_updated" in row


def test_rollback_reads_journal_before_connect(h, capsys):
    def no_connect(creds):
        raise AssertionError("connected before reading the journal")

    h.rt.make_ops = no_connect
    assert h.dhcp("--rollback", "missing.json", "-y") == 2
    assert "journal not found" in capsys.readouterr().out


def test_rollback_rejects_schema_1_exit_2(h, capsys, tmp_path):
    p = tmp_path / "dhcp-move-old.json"
    p.write_text(json.dumps({"schema": 1, "ports": []}))
    h.rt.make_ops = lambda creds: (_ for _ in ()).throw(AssertionError("connected"))
    assert h.dhcp("--rollback", str(p), "-y") == 2
    assert "unsupported journal schema 1" in capsys.readouterr().out


def test_journal_tmp_created_0600(h, monkeypatch):
    seen = []
    real_open = os.open

    def spy(path, flags, mode=0o777, *a, **kw):
        if str(path).endswith(".tmp"):
            seen.append((flags, mode))
        return real_open(path, flags, mode, *a, **kw)

    monkeypatch.setattr(jmod.os, "open", spy)
    two_agent_network(h)
    assert h.dhcp("--network", "net-a", "-y") == 0
    assert seen
    for flags, mode in seen:
        assert flags & os.O_EXCL and flags & os.O_CREAT and mode == 0o600
    if os.name == "posix":
        assert (os.stat(h.journals()[0]).st_mode & 0o777) == 0o600
    assert not [f for f in os.listdir(h.journal_dir) if f.endswith(".tmp")]


def test_journal_dir_used_for_rollback_relative_path(h, monkeypatch, tmp_path):
    two_agent_network(h)
    assert h.dhcp("--network", "net-a", "-y") == 0
    name = os.path.basename(h.journals()[0])
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert h.dhcp("--rollback", name, "--dry-run") == 0
    assert h.dhcp("--rollback", name, "-y") == 0
    assert h.journal()["status"] == "rolled_back"


def test_journal_never_contains_password(h):
    two_agent_network(h)
    assert h.dhcp("--network", "net-a", "-y") == 0
    text = open(h.journals()[0], encoding="utf-8").read()
    assert SRC_PASSWORD not in text
    data = json.loads(text)
    assert data["schema"] == 2 and data["tool"] == "dhcp-move"
    assert set(data["cloud"]) == {"auth_url", "username", "project_name", "region"}


def test_resume_when_selection_covers_journal_and_info_for_new_networks(h, capsys):
    import uuid as _uuid

    pid = str(_uuid.uuid4())
    h.src.add_project(pid, "proj-a")
    t = two_agent_network(h)
    h.src.networks_[t["net"].id].project_id = pid
    crash_once(h.src, "remove_agent")
    assert h.dhcp("--project", "proj-a", "-y") == 4
    # the project gains a network after the crash: same command still resumes the journal
    t2 = two_agent_network(h, name="net-b", cidr="10.1.0.0/24", segid=101)
    h.src.networks_[t2["net"].id].project_id = pid
    capsys.readouterr()
    assert h.dhcp("--project", "proj-a", "-y") == 0
    out = capsys.readouterr().out
    assert "RESUMING journal" in out
    assert f"not in the resumed journal, left for the next run: net-b ({t2['net'].id})" in out
    assert h.src.port(t2["p1"].id).fixed_ips[0]["ip_address"] == "10.1.0.2"  # untouched
    assert len(h.journals()) == 1
    # next run plans the new network in a new journal
    assert h.dhcp("--project", "proj-a", "-y") == 0
    assert h.src.port(t2["p1"].id).fixed_ips[0]["ip_address"] == "10.1.0.254"
    assert len(h.journals()) == 2


def test_resume_refuses_selection_not_covering_journal(h, capsys):
    two_agent_network(h)
    two_agent_network(h, name="net-b", cidr="10.1.0.0/24", segid=101)
    crash_once(h.src, "remove_agent")
    assert h.dhcp("--network", "net-a", "--network", "net-b", "-y") == 4
    path = h.journals()[0]
    capsys.readouterr()
    assert h.dhcp("--network", "net-a", "-y") == 3
    out = capsys.readouterr().out
    assert f"incomplete journal touches the same network(s): {path}" in out
    # a superset selection (or a different order) resumes it
    assert h.dhcp("--network", "net-b", "--network", "net-a", "-y") == 0
    assert "RESUMING journal" in capsys.readouterr().out


def test_journal_load_missing_keys_exit_2(h, capsys, tmp_path):
    p = tmp_path / "dhcp-move-broken.json"
    base = {"schema": 2, "tool": "dhcp-move", "transaction_id": "t", "created_at": "x", "status": "applied",
            "selection": {}}
    p.write_text(json.dumps(base))
    assert h.dhcp("--rollback", str(p), "-y") == 2
    assert "missing required key(s): ports (list)" in capsys.readouterr().out
    p.write_text(json.dumps(dict(base, ports=[{"network_id": "n", "port_id": "p"}])))
    assert h.dhcp("--rollback", str(p), "-y") == 2
    assert "ports[0].agent, ports[0].before" in capsys.readouterr().out
    q = tmp_path / "net-sync-broken.json"
    q.write_text(json.dumps(dict(base, tool="net-sync", networks=[{"src": {}}])))
    assert h.run("net-sync", "--dst-rc", "dst.rc", "--rollback", str(q), "-y") == 2
    assert "networks[0].dst" in capsys.readouterr().out
