"""Automatic destination quota changes must remain reversible across failures."""

from openstack import exceptions

from test_netsync import src_net


def _tight_quota(h, limit=0):
    h.dst.quotas["p-admin"] = {r: {"limit": limit, "used": 0, "reserved": 0}
                                for r in ("network", "subnet", "port")}


def _limits(h):
    return {r: h.dst.quotas["p-admin"][r]["limit"] for r in ("network", "subnet", "port")}


def test_auto_quota_dry_run_only_plans(h, capsys):
    src_net(h)
    _tight_quota(h)
    assert h.sync("--network", "vlan100-net", "--auto-quota", "--dry-run") == 0
    assert "raise 0 -> 1" in capsys.readouterr().out
    assert _limits(h) == {"network": 0, "subnet": 0, "port": 0}
    assert not h.journals("net-sync")


def test_auto_quota_apply_keeps_increase_and_rollback_restores(h):
    src_net(h)
    _tight_quota(h)
    assert h.sync("--network", "vlan100-net", "--auto-quota", "-y") == 0
    assert _limits(h) == {"network": 1, "subnet": 1, "port": 1}
    j = h.journal("net-sync")
    assert j["quota_changes"]["p-admin"]["network"] == {"before": 0, "target": 1, "state": "raised"}
    assert h.sync("--rollback", h.journals("net-sync")[0], "-y") == 0
    assert _limits(h) == {"network": 0, "subnet": 0, "port": 0}
    assert all(row["state"] == "restored" for row in h.journal("net-sync")["quota_changes"]["p-admin"].values())


def test_auto_quota_failure_before_create_restores_immediately(h, monkeypatch):
    src_net(h)
    _tight_quota(h)

    def reject(_attrs):
        raise exceptions.BadRequestException(message="invalid MTU")

    monkeypatch.setattr(h.dst, "create_network", reject)
    assert h.sync("--network", "vlan100-net", "--auto-quota", "-y") == 3
    assert _limits(h) == {"network": 0, "subnet": 0, "port": 0}
    assert h.journal("net-sync")["status"] == "aborted"


def test_auto_quota_defers_restore_until_partial_resources_deleted(h, monkeypatch, capsys):
    src_net(h)
    src_net(h, name="vlan101-net", cidr="10.101.0.0/24", segid=101)
    _tight_quota(h)
    original_create = h.dst.create_network
    original_delete = h.dst.delete_network
    calls = 0

    def fail_second(attrs):
        nonlocal calls
        calls += 1
        if calls == 2:
            h.dst.quotas["p-admin"]["network"]["used"] = 1
            h.dst.quotas["p-admin"]["subnet"]["used"] = 1
            h.dst.quotas["p-admin"]["port"]["used"] = 1
            raise exceptions.ConflictException(message="second VLAN in use")
        return original_create(attrs)

    def delete_and_release(network_id):
        original_delete(network_id)
        for row in h.dst.quotas["p-admin"].values():
            row["used"] = 0

    monkeypatch.setattr(h.dst, "create_network", fail_second)
    monkeypatch.setattr(h.dst, "delete_network", delete_and_release)
    assert h.sync("--network", "vlan100-net", "--network", "vlan101-net", "--auto-quota", "-y") == 4
    assert "quota restore pending" in capsys.readouterr().out
    assert _limits(h) == {"network": 2, "subnet": 2, "port": 2}
    assert h.sync("--rollback", h.journals("net-sync")[0], "-y") == 0
    assert _limits(h) == {"network": 0, "subnet": 0, "port": 0}
