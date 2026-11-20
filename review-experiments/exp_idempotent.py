"""E9: idempotency - DHCP port already at highest free pool IP drifts lower on every run."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace as NS

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('cdi', HERE / 'change_dhcp_ip.py')
cdi = importlib.util.module_from_spec(spec); spec.loader.exec_module(cdi)


def port(id, net, owner, ips, device_id=''):
    return NS(id=id, network_id=net, device_owner=owner, name='', device_id=device_id,
              fixed_ips=[{'subnet_id': s, 'ip_address': a} for s, a in ips])


class FakeNet:
    def __init__(self, networks, subnets, ports):
        self._n, self._s, self._p = networks, subnets, {p.id: p for p in ports}
    def networks(self): return iter(self._n)
    def subnets(self): return iter(self._s)
    def ports(self): return iter(self._p.values())
    def get_port(self, pid): return self._p[pid]
    def update_port(self, pid, **attrs):
        self.fixed_ips = attrs['fixed_ips']; self._p[pid].fixed_ips = attrs['fixed_ips']; return self._p[pid]


PA = 'aaaaaaaa-0000-0000-0000-000000000001'
net = NS(id='11111111-1111-1111-1111-111111111111', name='net1', project_id=PA)
sub = NS(id='s4', network_id=net.id, name='sub4', cidr='10.0.0.0/24', gateway_ip='10.0.0.1',
         allocation_pools=[{'start': '10.0.0.2', 'end': '10.0.0.254'}], is_dhcp_enabled=True, ipv6_address_mode=None)
args = NS(project=[], network=[], ip_version=None)

print('--- single DHCP port already at 10.0.0.254 (highest pool IP); 3 consecutive runs ---')
d1 = port('dddddddd-1111-1111-1111-111111111111', net.id, 'network:dhcp', [('s4', '10.0.0.254')], 'dhcp-h1')
conn = NS(network=FakeNet([net], [sub], [d1]), identity=NS(projects=lambda: iter([NS(id=PA, name='a')])))
for run in range(1, 4):
    entries, issues = cdi.plan_changes(conn, args)
    for e in entries:
        print(f'run {run}: {e["before"][0]["ip_address"]} -> {e["after"][0]["ip_address"]}')
        conn.network.update_port(e['port_id'], fixed_ips=e['after'])  # simulate -y
    if not entries:
        print(f'run {run}: no-op')

print('--- two DHCP ports already at .254/.253 ---')
d1 = port('dddddddd-1111-1111-1111-111111111111', net.id, 'network:dhcp', [('s4', '10.0.0.254')], 'dhcp-h1')
d2 = port('dddddddd-2222-2222-2222-222222222222', net.id, 'network:dhcp', [('s4', '10.0.0.253')], 'dhcp-h2')
conn = NS(network=FakeNet([net], [sub], [d1, d2]), identity=NS(projects=lambda: iter([NS(id=PA, name='a')])))
entries, issues = cdi.plan_changes(conn, args)
for e in entries:
    print(f'{e["port_id"][:13]}: {e["before"][0]["ip_address"]} -> {e["after"][0]["ip_address"]}')
