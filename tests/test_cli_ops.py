"""Exit codes (DESIGN-V2 §10) and the SDK wrapper contract (NeutronOps vs openstacksdk 4.x, FakeCloud)."""

import inspect
from unittest import mock

import pytest
import requests
from conftest import SRC_PASSWORD, two_agent_network
from fake_cloud import FakeCloud
from openstack import exceptions
from openstack.identity.v3 import _proxy as identity_proxy
from openstack.network.v2 import _proxy as network_proxy

from neutron_migrate import display
from neutron_migrate.neutron_ops import NeutronOps


def test_exit_codes(h, capsys):
    two_agent_network(h)
    # 0: dry-run / apply / nothing to do / rollback
    assert h.dhcp("--network", "net-a", "--dry-run") == 0
    # 2: usage errors
    assert h.dhcp("--network", "net-a") == 2                                   # neither --dry-run nor -y
    assert h.dhcp("--network", "net-a", "--dry-run", "-y") == 2                # both
    assert h.dhcp("--dry-run") == 2                                            # no selection
    assert h.dhcp("--network", "net-a", "--exclude", "10.0.0.x", "--dry-run") == 2
    assert h.dhcp("--network", "net-a", "--rollback", "j.json", "-y") == 2     # rollback + filter
    assert h.dhcp("--network", "net-a", "--pause", "-1", "-y") == 2
    h.rt.environ = {"OS_AUTH_URL": "x"}                                        # env missing variables
    assert h.dhcp("--network", "net-a", "--dry-run") == 2
    h.rt.environ = {k: v for k, v in h.rc_files["src.rc"].items()}
    # 3: preflight error, including non-admin credentials and failed auth
    h.src.admin = False
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    assert "admin credentials required" in capsys.readouterr().out
    h.src.admin = True
    h.src.auth_error = exceptions.HttpException(message=f"401 bad password {SRC_PASSWORD}")
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    out = capsys.readouterr().out
    assert "authentication failed" in out and SRC_PASSWORD not in out and "***" in out
    h.src.auth_error = None
    assert h.dhcp("--network", "nope", "--dry-run") == 3
    # 4: apply incomplete
    h.src.auto_adopt = False
    assert h.dhcp("--network", "net-a", "-y", "--agent-timeout", "4") == 4
    h.src.auto_adopt = True
    assert h.dhcp("--network", "net-a", "-y") == 0                             # rerun finishes
    # 5: rollback incomplete (old IP taken between check and update)
    path = h.journals()[0]
    h.src.fail_update.append(exceptions.ConflictException(message="IP already allocated"))
    assert h.dhcp("--rollback", path, "-y") == 5
    assert h.journal()["status"] == "rollback_incomplete"
    assert h.dhcp("--rollback", path, "-y") == 0                               # rerun continues
    # 1: unexpected error -> redacted traceback on stderr only
    capsys.readouterr()

    def boom(creds):
        raise RuntimeError(f"unexpected {SRC_PASSWORD}")

    h.rt.make_ops = boom
    assert h.dhcp("--network", "net-a", "--dry-run") == 1
    cap = capsys.readouterr()
    assert "RuntimeError" in cap.err and SRC_PASSWORD not in cap.err and SRC_PASSWORD not in cap.out
    # net-sync uses the same table
    assert h.run("net-sync", "--dst-rc", "dst.rc", "--dry-run") == 2


def _resp(status: int, body: bytes = b"") -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = body
    r.headers["content-type"] = "application/json"
    r.url = "http://neutron/v2.0/agents"
    return r


def _conn():
    conn = mock.Mock()
    conn.network = mock.create_autospec(network_proxy.Proxy, instance=True)
    conn.identity = mock.create_autospec(identity_proxy.Proxy, instance=True)
    conn.network.post.return_value = _resp(201, b"{}")
    conn.network.delete.return_value = _resp(204)
    return conn


def test_neutron_ops_calls_match_sdk_signatures():
    """Every NeutronOps method calls an existing openstacksdk proxy method with a valid signature
    (create_autospec raises TypeError otherwise)."""
    conn = _conn()
    ops = NeutronOps(conn)
    ops.check_auth()
    ops.find_project("p", domain_id="d")
    ops.projects()
    ops.find_domain("Default")
    ops.get_domain_name("default")
    ops.agents("DHCP agent")
    ops.hosting_agents("net")
    ops.networks(project_id="p", provider_network_type="vlan", provider_physical_network="physnet1",
                 provider_segmentation_id=100, name="n")
    ops.get_network("net")
    ops.create_network({"name": "n", "mtu": 1500, "tags": ["t"]})
    ops.delete_network("net")
    ops.subnets_of("net")
    ops.subnets(cidr="10.0.0.0/24")
    ops.get_subnet("s")
    ops.create_subnet({"cidr": "10.0.0.0/24", "gateway_ip": None})
    ops.delete_subnet("s")
    ops.ports_of("net", device_owner="network:dhcp", device_id="reserved_dhcp_port")
    ops.get_port("p")
    ops.update_fixed_ips("p", [{"subnet_id": "s", "ip_address": "10.0.0.254"}], 17)
    ops.set_tags("network", "net", ["a"])
    ops.set_tags("subnet", "s", ["a"])
    ops.extension_aliases()
    ops.quota_details("p")
    ops.add_agent("a", "net")
    ops.remove_agent("a", "net")
    n = conn.network
    n.agents.assert_called_with(agent_type="DHCP agent")
    n.network_hosting_dhcp_agents.assert_called_with("net")
    n.ports.assert_called_with(network_id="net", device_owner="network:dhcp", device_id="reserved_dhcp_port")
    n.update_port.assert_called_with("p", if_revision=17, fixed_ips=[{"subnet_id": "s", "ip_address": "10.0.0.254"}])
    n.delete_network.assert_called_with("net", ignore_missing=False)
    n.delete_subnet.assert_called_with("s", ignore_missing=False)
    n.get_quota.assert_called_with("p", details=True)
    n.post.assert_called_with("/agents/a/dhcp-networks", json={"network_id": "net"})
    n.delete.assert_called_with("/agents/a/dhcp-networks/net")
    conn.identity.find_project.assert_called_with("p", ignore_missing=True, domain_id="d")


def test_agent_add_remove_raise_on_http_error():
    """The SDK helpers ignore HTTP errors on these calls; the wrapper must not."""
    conn = _conn()
    ops = NeutronOps(conn)
    conn.network.post.return_value = _resp(409, b'{"NeutronError": {"message": "NetworkHostedByDHCPAgent"}}')
    with pytest.raises(exceptions.ConflictException):
        ops.add_agent("a", "net")
    conn.network.post.return_value = _resp(404, b'{"NeutronError": {"message": "InvalidDHCPAgent"}}')
    with pytest.raises(exceptions.NotFoundException):
        ops.add_agent("a", "net")
    conn.network.delete.return_value = _resp(404, b'{"NeutronError": {"message": "NotHosted"}}')
    with pytest.raises(exceptions.NotFoundException):
        ops.remove_agent("a", "net")
    # and the SDK helper really swallows it (why the wrapper does its own POST)
    from openstack.network.v2 import agent as sdk_agent

    session = mock.Mock()
    session.post.return_value = _resp(409, b'{"NeutronError": {"message": "x"}}')
    sdk_agent.Agent(id="a").add_agent_to_network(session, "net")  # no exception


def test_fake_cloud_matches_neutron_ops_interface():
    for name, fn in inspect.getmembers(NeutronOps, inspect.isfunction):
        if name.startswith("_"):
            continue
        fake = getattr(FakeCloud, name, None)
        assert fake is not None, name
        real_params = list(inspect.signature(fn).parameters)
        fake_params = list(inspect.signature(fake).parameters)
        assert real_params == fake_params, (name, real_params, fake_params)


def test_redact_and_issue_table():
    display.register_secret("hunter2")
    assert display.redact("x hunter2 y") == "x *** y"
    lines = display.format_table(("A", "LAST"), [("1", "very long last column " * 3)])
    assert lines[2].endswith("column")


def test_read_calls_retry_transient_errors_writes_do_not():
    from keystoneauth1 import exceptions as ks_exc

    conn = _conn()
    sleeps = []
    ops = NeutronOps(conn, sleep=sleeps.append)
    port = mock.Mock(id="p", network_id="n", device_owner="network:dhcp", device_id="d",
                     binding_host_id="h", status="ACTIVE", fixed_ips=[], allowed_address_pairs=[],
                     revision_number=3, project_id="pr")
    port.name = ""  # 'name' is special in the Mock constructor
    err503 = exceptions.HttpException(message="503", response=_resp(503))
    conn.network.get_port.side_effect = [err503, err503, port]
    assert ops.get_port("p").revision_number == 3
    assert conn.network.get_port.call_count == 3 and sleeps == [1, 2]
    # gives up after 3 retries (4 attempts)
    conn.network.get_port.side_effect = [err503] * 4
    with pytest.raises(exceptions.HttpException):
        ops.get_port("p")
    assert conn.network.get_port.call_count == 3 + 4
    # connection errors are transient too
    conn.network.agents.side_effect = [ks_exc.ConnectFailure("refused"), []]
    assert ops.agents("DHCP agent") == []
    # 4xx is not retried
    conn.network.networks.side_effect = exceptions.ForbiddenException(message="403", response=_resp(403))
    with pytest.raises(exceptions.ForbiddenException):
        ops.networks(project_id="x")
    assert conn.network.networks.call_count == 1
    # writes are never retried
    conn.network.update_port.side_effect = err503
    with pytest.raises(exceptions.HttpException):
        ops.update_fixed_ips("p", [], 3)
    assert conn.network.update_port.call_count == 1
    conn.network.post.return_value = _resp(503, b"{}")
    with pytest.raises(exceptions.HttpException):
        ops.add_agent("a", "n")
    assert conn.network.post.call_count == 1


def test_member_credentials_403_on_hosting_api_is_preflight_error(h, capsys):
    """Lab BUG-DM1: a 'member' can list agents but GET /networks/<id>/dhcp-agents is 403."""
    two_agent_network(h)

    def forbidden(network_id):
        raise exceptions.ForbiddenException(message="rule:get_dhcp-agents is disallowed by policy",
                                            response=_resp(403))

    h.src.hosting_agents = forbidden
    assert h.dhcp("--network", "net-a", "--dry-run") == 3
    cap = capsys.readouterr()
    assert "admin credentials required on the source cloud" in cap.out and "get_dhcp-agents" in cap.out
    assert cap.err == ""
    assert h.dhcp("--network", "net-a", "-y") == 3
    assert not h.journals()


def test_netsync_403_in_preflight_is_error(h, capsys):
    from test_netsync import src_net

    src_net(h)

    def forbidden(*a, **kw):
        raise exceptions.ForbiddenException(message="rule:get_network is disallowed by policy", response=_resp(403))

    h.dst.networks = forbidden
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    cap = capsys.readouterr()
    assert "admin credentials required on the source and dest clouds" in cap.out and cap.err == ""


def test_member_credentials_empty_agent_list_is_admin_error(h, capsys):
    """Lab OBS-DM-6 / OBS-NS6: for a member GET /agents is policy-filtered to [] (no 403)."""
    two_agent_network(h)
    assert h.dhcp("--network", "net-a", "-y") == 0
    path = h.journals()[0]
    h.src.agents_hidden = True
    capsys.readouterr()
    for argv in (("--network", "net-a", "--dry-run"), ("--network", "net-a", "-y"), ("--rollback", path, "--dry-run"),
                 ("--rollback", path, "-y")):
        assert h.dhcp(*argv) == 3, argv
        out = capsys.readouterr().out
        assert "admin credentials required on the source cloud (GET /agents returned no DHCP agent" in out
        assert "DHCP agent not found" not in out
    assert h.journal()["status"] == "applied"


def test_netsync_member_dest_no_bogus_ovn_warn(h, capsys):
    from test_netsync import src_net

    src_net(h)
    h.dst.agents_hidden = True
    h.dst.identity_forbidden = True
    assert h.sync("--network", "vlan100-net", "-y") == 3
    out = capsys.readouterr().out
    assert "admin credentials required on the dest cloud (GET /agents returned an empty list" in out
    assert "OVN Controller agent" not in out
    h.dst.agents_hidden = False
    h.src.agents_hidden = True
    assert h.sync("--network", "vlan100-net", "--dry-run") == 3
    assert "admin credentials required on the source cloud" in capsys.readouterr().out
