"""P4 verification (DESIGN-V2 §4): API signals + optional data-plane --verify-cmd."""

from __future__ import annotations

import ipaddress
import shlex

from neutron_migrate.common import same_fixed
from neutron_migrate.neutron_ops import RESERVED_DHCP_PORT

POLL_INTERVAL = 2.0


def api_state(ops, entry: dict, target_fixed: list) -> tuple[list[str], object]:
    """Return (failing conditions, port). Empty list == applied.

    Conditions: device_id == agent's, binding_host_id == host, status ACTIVE,
    fixed_ips == target, agent in hosting set (and hosting set == hosting_before),
    no reserved_dhcp_port left on the network.
    """
    net = entry["network_id"]
    agent = entry["agent"]
    port = ops.get_port(entry["port_id"])
    bad = []
    if port is None:
        return ["port no longer exists"], None
    if port.device_id != agent["device_id"]:
        bad.append(f"device_id={port.device_id or '-'}")
    if port.binding_host_id != agent["host"]:
        bad.append(f"binding_host_id={port.binding_host_id or '-'}")
    if port.status != "ACTIVE":
        bad.append(f"status={port.status}")
    if not same_fixed(port.fixed_ips, target_fixed):
        bad.append("fixed_ips=" + ", ".join(f["ip_address"] for f in port.fixed_ips))
    hosting = sorted(a.id for a in ops.hosting_agents(net))
    if agent["id"] not in hosting:
        bad.append(f"agent {agent['host']} not hosting the network")
    elif hosting != sorted(entry["hosting_agents_before"]):
        bad.append("hosting agents differ from before: " + ", ".join(hosting))
    reserved = ops.ports_of(net, device_id=RESERVED_DHCP_PORT)
    if reserved:
        bad.append("reserved_dhcp_port present: " + ", ".join(p.id for p in reserved))
    return bad, port


def v4_ips(fixed: list) -> list[str]:
    return all_ips(fixed, version=4)


def all_ips(fixed: list, version: int | None = None) -> list[str]:
    out = []
    for f in fixed:
        try:
            if version is None or ipaddress.ip_address(f["ip_address"]).version == version:
                out.append(f["ip_address"])
        except ValueError:
            continue
    return out


def render_verify_cmd(template: str, entry: dict, target_fixed: list) -> str:
    """Substitute {host} {network_id} {port_id} {ip} {ips} (shell-quoted); other braces untouched."""
    ips = all_ips(target_fixed)
    values = {
        "{host}": entry["agent"]["host"],
        "{network_id}": entry["network_id"],
        "{port_id}": entry["port_id"],
        "{ip}": ips[0] if ips else "",
        "{ips}": " ".join(ips),
    }
    out = template
    for key, val in values.items():
        quoted = " ".join(shlex.quote(v) for v in val.split()) if key == "{ips}" else shlex.quote(val)
        out = out.replace(key, quoted)
    return out


def manual_checks(entry: dict) -> list[str]:
    net = entry["network_id"]
    host = entry["agent"]["host"]
    return [
        f"on {host}: ip netns exec qdhcp-{net} ip -br addr",
        f"on {host}: ps -ef | grep dnsmasq | grep {net}",
        f'on {host}: grep -E "reserved|Starting network {net}" /var/log/kolla/neutron/dhcp-agent.log',
    ]
