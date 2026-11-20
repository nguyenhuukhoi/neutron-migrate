"""Local experiments against change_dhcp_ip.py with a fake openstacksdk connection.
Run: python -I exp_review.py
"""
import importlib.util, io, json, sys, types, contextlib, tempfile, os
from pathlib import Path
from types import SimpleNamespace as NS

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('cdi', HERE / 'change_dhcp_ip.py')
cdi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cdi)


def port(id, net, owner, ips, name='', device_id=''):
    return NS(id=id, network_id=net, device_owner=owner, name=name, device_id=device_id,
              fixed_ips=[{'subnet_id': s, 'ip_address': a} for s, a in ips])


class FakeNet:
    def __init__(self, networks, subnets, ports, raise_409_on=None):
        self._n, self._s, self._p = networks, subnets, {p.id: p for p in ports}
        self.raise_409_on = raise_409_on or set()
        self.updates = []
    def networks(self): return iter(self._n)
    def subnets(self): return iter(self._s)
    def ports(self): return iter(self._p.values())
    def get_port(self, pid): return self._p[pid]
    def update_port(self, pid, **attrs):
        self.updates.append((pid, attrs))
        if pid in self.raise_409_on:
            import openstack.exceptions as e
            raise e.ConflictException('ConflictException: 409: Client Error for url: ..., IP address 10.0.0.254 already allocated in subnet 1111')
        self._p[pid].fixed_ips = attrs['fixed_ips']
        return self._p[pid]


class FakeIdentity:
    def __init__(self, projects, forbidden=False):
        self._p, self.forbidden = projects, forbidden
    def projects(self):
        if self.forbidden:
            import openstack.exceptions as e
            raise e.ForbiddenException('ForbiddenException: 403: You are not authorized to perform the requested action: identity:list_projects')
        return iter(self._p)


def args(**kw):
    d = dict(project=[], network=[], ip_version=None)
    d.update(kw)
    return NS(**d)


PA, PB = 'aaaaaaaa-0000-0000-0000-000000000001', 'bbbbbbbb-0000-0000-0000-000000000002'
projects = [NS(id=PA, name='project-a'), NS(id=PB, name='project-b')]

def section(t):
    print('\n' + '=' * 8, t, '=' * 8)

# ---------------------------------------------------------------- E1: SLAAC subnet aborts whole run
section('E1 dual-stack network: IPv4 + IPv6 SLAAC, no --ip-version')
net1 = NS(id='11111111-1111-1111-1111-111111111111', name='net-dual', project_id=PA)
s4 = NS(id='s4', network_id=net1.id, name='sub4', cidr='10.0.0.0/24', gateway_ip='10.0.0.1',
        allocation_pools=[{'start': '10.0.0.2', 'end': '10.0.0.254'}], is_dhcp_enabled=True, ipv6_address_mode=None)
s6 = NS(id='s6', network_id=net1.id, name='sub6', cidr='2001:db8::/64', gateway_ip='2001:db8::1',
        allocation_pools=[{'start': '2001:db8::2', 'end': '2001:db8::ffff:ffff:ffff:ffff'}], is_dhcp_enabled=True, ipv6_address_mode='slaac')
dhcp1 = port('dddddddd-1111-1111-1111-111111111111', net1.id, 'network:dhcp', [('s4', '10.0.0.2'), ('s6', '2001:db8::f816:3eff:fe00:1')], device_id='dhcp-host1-net1')
vm1 = port('vm1', net1.id, 'compute:nova', [('s4', '10.0.0.254')])
conn = NS(network=FakeNet([net1], [s4, s6], [dhcp1, vm1]), identity=FakeIdentity(projects))
entries, issues = cdi.plan_changes(conn, args())
print('entries:', [(e['port_id'], e['after']) for e in entries])
print('issues :', issues)
print('=> with --ip-version 4:')
entries, issues = cdi.plan_changes(conn, args(ip_version=4))
print('entries:', [(e['port_id'], e['after']) for e in entries]); print('issues :', issues)

# ---------------------------------------------------------------- E2: --project + --network same name in 2 projects
section('E2 --project project-a --network shared-name (name exists in A and B)')
nA = NS(id='aaaa1111-1111-1111-1111-111111111111', name='web', project_id=PA)
nB = NS(id='bbbb2222-2222-2222-2222-222222222222', name='web', project_id=PB)
sA = NS(id='sA', network_id=nA.id, name='subA', cidr='10.1.0.0/24', gateway_ip='10.1.0.1', allocation_pools=[{'start': '10.1.0.2', 'end': '10.1.0.254'}], is_dhcp_enabled=True, ipv6_address_mode=None)
sB = NS(id='sB', network_id=nB.id, name='subB', cidr='10.2.0.0/24', gateway_ip='10.2.0.1', allocation_pools=[{'start': '10.2.0.2', 'end': '10.2.0.254'}], is_dhcp_enabled=True, ipv6_address_mode=None)
dA = port('dddddddd-aaaa-aaaa-aaaa-aaaaaaaaaaaa', nA.id, 'network:dhcp', [('sA', '10.1.0.2')])
dB = port('dddddddd-bbbb-bbbb-bbbb-bbbbbbbbbbbb', nB.id, 'network:dhcp', [('sB', '10.2.0.2')])
conn = NS(network=FakeNet([nA, nB], [sA, sB], [dA, dB]), identity=FakeIdentity(projects))
try:
    print(cdi.plan_changes(conn, args(project=['project-a'], network=['web']))[0])
except Exception as e:
    print('RAISED:', type(e).__name__, e)

# ---------------------------------------------------------------- E3: non-admin / identity 403 without --project
section('E3 identity.projects() 403 although no --project given')
conn = NS(network=FakeNet([nA], [sA], [dA]), identity=FakeIdentity(projects, forbidden=True))
try:
    print(cdi.plan_changes(conn, args()))
except Exception as e:
    print('RAISED:', type(e).__name__, str(e)[:90])

# ---------------------------------------------------------------- E4: print_plan truncation of UUID fallbacks + 2 IPs same subnet
section('E4 print_plan: unnamed resources shown by UUID (truncated to 30) + port with 2 IPs on same subnet')
nU = NS(id='cccccccc-3333-3333-3333-333333333333', name='', project_id=PA)
sU = NS(id='dddddddd-4444-4444-4444-444444444444', network_id=nU.id, name='', cidr='10.3.0.0/24', gateway_ip='10.3.0.1', allocation_pools=[{'start': '10.3.0.2', 'end': '10.3.0.254'}], is_dhcp_enabled=True, ipv6_address_mode=None)
dU = port('eeeeeeee-5555-5555-5555-555555555555', nU.id, 'network:dhcp', [(sU.id, '10.3.0.2'), (sU.id, '10.3.0.3')])
conn = NS(network=FakeNet([nU], [sU], [dU]), identity=FakeIdentity(projects))
entries, issues = cdi.plan_changes(conn, args())
print('after =', entries[0]['after'])
cdi.print_plan(entries)

# ---------------------------------------------------------------- E5: /31 and /30 clamp, gateway exclusion
section('E5 candidates() on /31, /30, /32')
for cidr, pool, gw in (('10.9.0.0/31', ('10.9.0.0', '10.9.0.1'), None),
                       ('10.9.0.0/30', ('10.9.0.1', '10.9.0.2'), '10.9.0.1'),
                       ('10.9.0.5/32', ('10.9.0.5', '10.9.0.5'), None)):
    s = NS(cidr=cidr, gateway_ip=gw, allocation_pools=[{'start': pool[0], 'end': pool[1]}], ipv6_address_mode=None)
    r, g = cdi.candidates(s)
    import ipaddress
    print(cidr, '->', [(str(ipaddress.ip_address(a)), str(ipaddress.ip_address(b))) for a, b in r], 'gw', g,
          'pick', cdi.pick(r, {g} if g is not None else set()))

# ---------------------------------------------------------------- E6: 409 on 2nd port -> journal, then rollback preview output
section('E6 apply with 409 on the 2nd port, then --rollback preview (stdout/stderr order as seen in a pipe)')
n2 = NS(id='22222222-2222-2222-2222-222222222222', name='net-two-agents', project_id=PA)
s2 = NS(id='s2', network_id=n2.id, name='sub2', cidr='10.5.0.0/24', gateway_ip='10.5.0.1', allocation_pools=[{'start': '10.5.0.2', 'end': '10.5.0.254'}], is_dhcp_enabled=True, ipv6_address_mode=None)
d21 = port('dddddddd-2121-2121-2121-212121212121', n2.id, 'network:dhcp', [('s2', '10.5.0.2')], device_id='dhcp-host1-net2')
d22 = port('dddddddd-2222-2222-2222-222222222222', n2.id, 'network:dhcp', [('s2', '10.5.0.3')], device_id='dhcp-host2-net2')
fn = FakeNet([n2], [s2], [d21, d22], raise_409_on={'dddddddd-2222-2222-2222-222222222222'})
conn = NS(network=fn, identity=FakeIdentity(projects))
entries, issues = cdi.plan_changes(conn, args())
tmp = Path(tempfile.mkdtemp()) / 'j.json'
journal = {'schema': 1, 'transaction_id': 'x', 'created_at': 'now', 'status': 'in_progress', 'ports': entries}
cdi.write_json(tmp, journal)
try:
    cdi.execute(conn, journal, tmp)
except Exception as e:
    print('FAILED:', e)
j = json.loads(tmp.read_text())
print('journal status:', j['status'], [(e['port_id'][:13], e['status']) for e in j['ports']])
print('--- rollback preview (what the user sees):')
print('ROLLBACK:', len(j['ports']), 'ports; issues:', len(cdi.validate(conn, j['ports'], restore=True)))
cdi.print_plan(j['ports'], restore=True)
print('(note: port ...2222 was never changed, yet CURRENT IP column shows 10.5.0.253)')

# ---------------------------------------------------------------- E7: validate() message format with a drifted port
section('E7 validate(): message when the port drifted (agent added a subnet)')
fn._p['dddddddd-2121-2121-2121-212121212121'].fixed_ips.append({'subnet_id': 's2b', 'ip_address': '10.6.0.2'})
for i in cdi.validate(conn, j['ports'], restore=True):
    print('ERROR:', i)

# ---------------------------------------------------------------- E8: argparse behaviours
section('E8 argparse')
import subprocess
py = sys.executable
for argv in (['--rollback', 'x.json'], ['--dry-run', '-y'], ['--project', 'a', 'b', '--project', 'c', '--dry-run'],
             ['--rollback', 'x.json', '--ip-version', '4', '-y'], ['--journal-dir', 'zz', '--rollback', 'x.json', '--dry-run']):
    r = subprocess.run([py, '-I', str(HERE / 'change_dhcp_ip.py'), *argv], capture_output=True, text=True,
                       env={**os.environ, 'OS_CLOUD': 'nonexistent'})
    print(argv, '-> rc', r.returncode, '|', (r.stderr.strip().splitlines() or r.stdout.strip().splitlines() or [''])[-1][:110])
