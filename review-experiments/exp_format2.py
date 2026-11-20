"""Design sketch v2: occupied dict (ip -> owner), pick() unchanged in spirit, plan table with one
extra column LAST IP STATUS explaining only why the subnet's last usable IP was not taken.
Error table + failure summary also shown. Fake data only."""
import ipaddress, json, sys
from collections import defaultdict
from types import SimpleNamespace as NS


# ---------------------------------------------------------------- occupied: subnet_id -> {int(ip): owner}
def build_occupied(local_ports, subnets):
    occ = defaultdict(dict)
    for p in local_ports:
        for f in p.fixed_ips or []:
            occ[f['subnet_id']][int(ipaddress.ip_address(f['ip_address']))] = {
                'kind': 'port', 'port_id': p.id, 'port_name': p.name or '', 'device_owner': p.device_owner}
    for s in subnets:
        if s.gateway_ip:
            occ[s.id].setdefault(int(ipaddress.ip_address(s.gateway_ip)), {'kind': 'gateway'})
    return occ


def last_usable(subnet_cidr):
    net = ipaddress.ip_network(subnet_cidr, strict=False)
    if net.version == 4 and net.prefixlen <= 30:
        return int(net.broadcast_address) - 1
    return int(net[-1])                       # /31, /32 and IPv6: last address of the prefix


def pick(ranges, occ, self_ip=None):
    """Highest free pool address; returns self_ip untouched if it is already the best one (idempotent)."""
    for low, high in sorted(ranges, key=lambda r: r[1], reverse=True):
        c = high
        while c >= low:
            if c == self_ip or c not in occ:
                return c
            c -= 1
    return None


def last_ip_status(subnet_cidr, ranges, occ, target, self_port_id=None):
    """One short string: why the subnet's last usable IP is not the target ('-' when it is)."""
    last = last_usable(subnet_cidr)
    if target == last:
        return '-'
    ip = str(ipaddress.ip_address(last))
    pool_end = max(h for _, h in ranges)
    if last > pool_end:
        return f'{ip}: outside allocation_pool (pool ends {ipaddress.ip_address(pool_end)})'
    rec = occ.get(last)
    if rec is None:
        return f'{ip}: free but below a higher pool address?'   # cannot happen with sorted ranges; defensive
    if rec['kind'] == 'gateway':
        return f'{ip}: gateway'
    if rec['kind'] == 'dhcp-plan':
        return f'{ip}: taken by DHCP port {rec["port_name"] or rec["port_id"][:8]} in this plan'
    who = rec['port_name'] or rec['port_id'][:8]
    return f'{ip}: used by port {who} ({rec["device_owner"]})'


def owner_json(rec, ip_int):
    return {'ip': str(ipaddress.ip_address(ip_int)), **rec}


# ---------------------------------------------------------------- table printer (full UUIDs; last column free width)
def print_table(headers, rows, stream=sys.stdout):
    if not rows:
        print('No IP changes planned.', file=stream); return
    w = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]
    fmt = lambda r: '  '.join([str(v).ljust(w[i]) for i, v in enumerate(r[:-1])] + [str(r[-1])]).rstrip()
    print(fmt(headers), file=stream); print('  '.join('-' * x for x in w), file=stream)
    for r in rows: print(fmt(r), file=stream)


def print_plan_v2(entries):
    headers = ('PROJECT', 'NETWORK', 'SUBNET', 'PORT', 'CURRENT IP', 'TARGET IP', 'LAST IP STATUS')
    rows = [(e['project'], e['network'], c['subnet'], e['port'], c['old'], c['new'], c['last_ip_status'])
            for e in entries for c in e['changes']]
    print_table(headers, rows)


def print_errors(errors):
    print_table(('NETWORK', 'SUBNET', 'PORT', 'REASON'),
                [(e.get('network', '-'), e.get('subnet', '-'), e.get('port', '-'), e['reason']) for e in errors],
                stream=sys.stdout)   # same stream as the table -> no interleaving when piped


# ---------------------------------------------------------------- fake data
P = lambda i, n, o, ips_: NS(id=i, name=n, device_owner=o, fixed_ips=[{'subnet_id': s, 'ip_address': a} for s, a in ips_])
S = lambda i, n, cidr, gw, start, end: NS(id=i, name=n, cidr=cidr, gateway_ip=gw, allocation_pools=[{'start': start, 'end': end}])
NET = '11111111-2222-3333-4444-555555555555'
subnets = {
    's4a': S('s4a', 'sub-v4-a', '10.0.0.0/24', '10.0.0.1', '10.0.0.2', '10.0.0.254'),   # .254 used by a VM
    's4b': S('s4b', 'sub-v4-b', '10.1.0.0/24', '10.1.0.254', '10.1.0.2', '10.1.0.253'),  # gateway is the last IP
    's4c': S('s4c', 'sub-v4-c', '10.2.0.0/24', '10.2.0.1', '10.2.0.2', '10.2.0.200'),    # pool ends before last IP
    's4d': S('s4d', 'sub-v4-d', '10.3.0.0/24', '10.3.0.1', '10.3.0.2', '10.3.0.254'),    # free -> target == last IP
    's6':  S('s6', 'sub-v6', '2001:db8::/64', '2001:db8::1', '2001:db8::2', '2001:db8::ffff:ffff:ffff:ffff'),
}
ports = [
    P('6f1c2a30-1111-4e2b-9c0d-aaaaaaaaaaaa', 'vm-web-01', 'compute:nova', [('s4a', '10.0.0.254')]),
    P('6f1c2a30-9999-4e2b-9c0d-aaaaaaaaaaaa', '', 'network:router_interface', [('s4b', '10.1.0.254')]),
    P('6f1c2a30-3333-4e2b-9c0d-cccccccccccc', '', 'network:dhcp', [('s4a', '10.0.0.2'), ('s4b', '10.1.0.2'), ('s4c', '10.2.0.2'), ('s4d', '10.3.0.2'), ('s6', '2001:db8::2')]),  # dhcp agent host1
    P('6f1c2a30-4444-4e2b-9c0d-dddddddddddd', '', 'network:dhcp', [('s4a', '10.0.0.3'), ('s4d', '10.3.0.3'), ('s6', '2001:db8::3')]),  # dhcp agent host2
    P('6f1c2a30-5555-4e2b-9c0d-eeeeeeeeeeee', 'db-01', 'compute:nova', [('s6', '2001:db8::ffff:ffff:ffff:ffff')]),
]
occ = build_occupied(ports, subnets.values())
entries, journal_entries = [], []
for dp in [p for p in ports if p.device_owner == 'network:dhcp']:
    changes, j_after, j_occupant = [], [], {}
    for f in dp.fixed_ips:
        s = subnets[f['subnet_id']]
        ranges = [(int(ipaddress.ip_address(pl['start'])), int(ipaddress.ip_address(pl['end']))) for pl in s.allocation_pools]
        self_ip = int(ipaddress.ip_address(f['ip_address']))
        t = pick(ranges, occ[s.id], self_ip=self_ip)
        status = last_ip_status(s.cidr, ranges, occ[s.id], t)
        if t != self_ip:
            occ[s.id][t] = {'kind': 'dhcp-plan', 'port_id': dp.id, 'port_name': dp.name, 'device_owner': 'network:dhcp'}
            changes.append({'subnet': s.name, 'old': f['ip_address'], 'new': str(ipaddress.ip_address(t)), 'last_ip_status': status})
            last = last_usable(s.cidr)
            if last in occ[s.id]:
                j_occupant[s.id] = owner_json(occ[s.id][last], last)
        j_after.append({'subnet_id': s.id, 'ip_address': str(ipaddress.ip_address(t))})
    if changes:
        entries.append({'project': 'project-a', 'network': NET, 'port': dp.id, 'changes': changes})
        journal_entries.append({'port_id': dp.id, 'before': dp.fixed_ips, 'after': j_after, 'last_ip_occupant': j_occupant})

print('### AFTER: plan table with LAST IP STATUS (stdout)\n')
print_plan_v2(entries)
print('\n### AFTER: preflight errors as a table (same stream, full UUIDs, IPs as lists)\n')
print_errors([
    {'network': f'net-dual ({NET})', 'subnet': 'sub6 (22222222-2222-2222-2222-222222222222)',
     'port': '(unnamed) 33333333-3333-3333-3333-333333333333', 'reason': 'IPv6 mode slaac is not dhcpv6-stateful; pass --ip-version 4 to skip IPv6'},
    {'network': f'net-two-agents ({NET})', 'subnet': 'sub2', 'port': '(unnamed) 55555555-5555-5555-5555-555555555555',
     'reason': 'fixed_ips drifted: expected [10.5.0.254]  actual [10.5.0.254, 10.6.0.2]'},
])
print('\n### AFTER: failure summary from execute()\n')
print('FAILED at port 2/4  network=net-two-agents (4444...)  subnet=sub2  port=5555...  10.5.0.3 -> 10.5.0.253')
print('  reason      : 409 Conflict: IP address 10.5.0.253 already allocated in subnet 2222...')
print('  applied     : 1 port   dddddddd-2121...  10.5.0.2 -> 10.5.0.254')
print('  not applied : 2 ports  (status pending)')
print('  journal     : ./dhcp-ip-journals/dhcp-ip-<tx>.json      rollback: --rollback <journal> -y')
print('\n### journal entry sketch (occupant detail kept for audit)\n')
print(json.dumps(journal_entries[0], indent=1)[:1200])
