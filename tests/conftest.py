from __future__ import annotations

import glob
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from fake_cloud import FakeClock, FakeCloud, ovn_controller  # noqa: E402

from neutron_migrate import display, rc  # noqa: E402
from neutron_migrate.cli import main  # noqa: E402
from neutron_migrate.runtime import Runtime  # noqa: E402

SRC_PASSWORD = "s3cr3t-SRC-pw"
DST_PASSWORD = "s3cr3t-DST-pw"
SRC_ENV = {
    "OS_AUTH_URL": "https://src.example:5000/v3",
    "OS_USERNAME": "admin",
    "OS_PASSWORD": SRC_PASSWORD,
    "OS_PROJECT_NAME": "admin",
    "OS_USER_DOMAIN_NAME": "Default",
    "OS_PROJECT_DOMAIN_NAME": "Default",
    "OS_REGION_NAME": "RegionOne",
    "OS_INTERFACE": "internal",
}
DST_ENV = dict(SRC_ENV, OS_AUTH_URL="https://dst.example:5000/v3", OS_PASSWORD=DST_PASSWORD)


class Harness:
    """Fake source (ML2/OVS) + dest (ML2/OVN) clouds, fake clock, fake rc loader."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.clock = FakeClock()
        self.src = FakeCloud(self.clock)
        self.dst = FakeCloud(self.clock, ovn=True)
        ovn_controller(self.dst)
        self.journal_dir = str(tmp_path / "journals")
        self.cmds: list[tuple[str, float]] = []
        self.cmd_rc = 0
        self.rc_files = {"src.rc": dict(SRC_ENV), "dst.rc": dict(DST_ENV)}
        self.rt = Runtime(time=self.clock.time, sleep=self.clock.sleep, run_cmd=self._run_cmd,
                          isatty=lambda: False, getpass=lambda prompt: "", environ=dict(SRC_ENV),
                          make_ops=self._make_ops, load_rc=self._load_rc)

    def _run_cmd(self, cmd: str, timeout: float) -> int:
        self.cmds.append((cmd, timeout))
        return self.cmd_rc

    def _make_ops(self, creds):
        return self.src if "src." in creds.auth_url else self.dst

    def _load_rc(self, path, rt):
        values = self.rc_files.get(os.path.basename(path))
        if values is None:
            from neutron_migrate.errors import UsageError

            raise UsageError(f"rc file not found: {path}")
        return rc._validate(rc.RcCreds(values=dict(values), source=path))

    def run(self, *argv: str) -> int:
        return main(list(argv), self.rt)

    def dhcp(self, *argv: str) -> int:
        return self.run("dhcp-move", "--journal-dir", self.journal_dir, *argv)

    def sync(self, *argv: str) -> int:
        return self.run("net-sync", "--src-rc", "src.rc", "--dst-rc", "dst.rc", "--journal-dir", self.journal_dir,
                        *argv)

    def journals(self, tool: str = "dhcp-move") -> list[str]:
        return sorted(glob.glob(os.path.join(self.journal_dir, f"{tool}-*.json")))

    def journal(self, tool: str = "dhcp-move") -> dict:
        paths = self.journals(tool)
        assert len(paths) == 1, paths
        with open(paths[0], encoding="utf-8") as fh:
            return json.load(fh)


@pytest.fixture(autouse=True)
def _clear_secrets():
    display.clear_secrets()
    yield
    display.clear_secrets()


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def two_agent_network(h, name="net-a", cidr="10.0.0.0/24", vm_last=False, segid=100, network_type="vlan"):
    """net with 2 DHCP agents (.2 on net1, .3 on net2) + one VM; returns a namespace dict."""
    c = h.src
    a1 = next((a for a in c.agents_.values() if a.host == "net1"), None) or c.new_agent("net1")
    a2 = next((a for a in c.agents_.values() if a.host == "net2"), None) or c.new_agent("net2")
    net = c.add_network(name, segid=segid, network_type=network_type)
    sub = c.add_subnet(net, cidr, name=f"sub-{name}")
    import ipaddress

    n = ipaddress.ip_network(cidr)
    p1 = c.add_dhcp_port(net, a1, [(sub, str(n.network_address + 2))])
    p2 = c.add_dhcp_port(net, a2, [(sub, str(n.network_address + 3))])
    vm = c.add_port(net, [(sub, str(n.broadcast_address - 1) if vm_last else str(n.network_address + 10))],
                    name="vm-web-01")
    return {"net": net, "sub": sub, "a1": a1, "a2": a2, "p1": p1, "p2": p2, "vm": vm}
