"""Design sketch: occupied-with-reasons, pick() with skip list, plan table with WHY NOT HIGHER column,
error table, and failure summary. Runs on fake data only (no cloud)."""
import ipaddress
import sys
from collections import defaultdict
from types import SimpleNamespace as NS

# ----------------------------------------------------------------- 1. occupied: int -> reason record
GATEWAY, PLANNED, BROADCAST, NETWORK, OUTSIDE_POOL = 'gateway', 'dhcp-plan', 'broadcast', 'network', 'outside-pool'


def build_occupied(local_ports):
    """dict[subnet_id][int(ip)] -> {'kind': 'port'|..., 'port_id', 'port_name', 'device_owner'}"""
    occupied = defaultdict(dict)
    for p in local_ports:
        for f in p.fixed_ips or []:
            occupied[f['subnet_id']][int(ipaddress.ip_address(f['ip_address']))] = {
                'kind': 'port', 'port_id': p.id, 'port_name': p.name or '', 'device_owner': p.device_owner}
    return occupied


def pick(subnet_cidr, ranges, forbidden, self_ip=None):
    """Return (target:int|None, skipped:list[dict]). skipped covers every address above the target,
    from the CIDR's top address down, with a reason each (uncapped here; cap at render time)."""
    net = ipaddress.ip_network(subnet_cidr, strict=False)
    top = int(net.broadcast_address) if net.version == 4 else int(net[-1])
    skipped = []
    pool_members = set()
    # walk from the top of the CIDR downwards so 'outside allocation_pool' gaps are explained too
    ranges = sorted(ranges, key=lambda r: r[1], reverse=True)
    cursor = top
    for low, high in ranges:
        # addresses between cursor and high are outside every pool (or special)
        while cursor > high:
            if net.version == 4 and cursor == int(net.broadcast_address) and net.prefixlen <= 30:
                skipped.append({'ip': cursor, 'reason': BROADCAST})
            else:
                skipped.append({'ip': cursor, 'reason': OUTSIDE_POOL})
            cursor -= 1
            if len(skipped) > 4096:          # IPv6 safety valve: summarize huge gaps
                skipped.append({'ip': None, 'reason': f'gap down to {ipaddress.ip_address(high + 1)}'})
                cursor = high
                break
        while cursor >= low:
            if cursor == self_ip:
                return cursor, skipped          # already at the best spot -> no-op
            rec = forbidden.get(cursor)
            if rec is None:
                return cursor, skipped
            skipped.append({'ip': cursor, **rec})
            cursor -= 1
    return None, skipped


# ----------------------------------------------------------------- 2. compact rendering of a skip list
def short_ip(ip_int, version):
    ip = ipaddress.ip_address(ip_int)
    if version == 4:
        return '.' + str(ip).rsplit('.', 1)[1]
    return '::' + str(ip).rsplit(':', 1)[1] if '::' in str(ip) else str(ip)


def render_skipped(skipped, version, limit):
    if not skipped:
        return '-'
    parts = []
    for rec in skipped[:limit]:
        if rec['ip'] is None:
            parts.append(rec['reason']); continue
        ip = short_ip(rec['ip'], version)
        kind = rec.get('kind') or rec['reason']
        if kind == 'port':
            who = rec['port_name'] or rec['port_id'][:8]
            parts.append(f"{ip} port {who} ({rec['device_owner']})")
        else:
            parts.append(f'{ip} {kind}')
    more = len(skipped) - limit
    if more > 0:
        parts.append(f'+{more} more')
    return '; '.join(parts)


# ----------------------------------------------------------------- 3. plan table (full UUIDs, last column free-width)
def print_table(headers, rows, max_fixed=None, stream=sys.stdout):
    if not rows:
        print('No IP changes planned.', file=stream); return
    n = len(headers)
    widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(n)]
    if max_fixed:
        widths[:-1] = [min(w, max_fixed) for w in widths[:-1]]
    def fmt(r):
        cells = [str(v).ljust(widths[i]) for i, v in enumerate(r[:-1])]
        return '  '.join(cells + [str(r[-1])]).rstrip()
    print(fmt(headers), file=stream)
    print('  '.join('-' * w for w in widths), file=stream)
    for r in rows:
        print(fmt(r), file=stream)


def print_plan_v2(entries, reasons=3):
    headers = ('PROJECT', 'NETWORK', 'SUBNET', 'PORT', 'CURRENT IP', 'TARGET IP', 'WHY NOT HIGHER')
    rows = []
    for e in entries:
        for ch in e['changes']:                # one record per (subnet, old, new) - lists, not dicts
            version = ipaddress.ip_address(ch['new']).version
            rows.append((e['project_name'] or e['project_id'], e['network_name'] or e['network_id'],
                         ch['subnet_name'] or ch['subnet_id'], e['port_name'] or e['port_id'],
                         ch['old'], ch['new'], render_skipped(ch['skipped'], version, reasons)))
    print_table(headers, rows)


def print_errors(errors):
    """errors: list of dict(network, subnet, port, reason) -> table on stderr, full UUIDs."""
    headers = ('NETWORK', 'SUBNET', 'PORT', 'REASON')
    rows = [(e.get('network') or '-', e.get('subnet') or '-', e.get('port') or '-', e['reason']) for e in errors]
    print_table(headers, rows, stream=sys.stderr)


def ips(fixed):
    return ', '.join(f['ip_address'] for f in fixed) or '(none)'


# ----------------------------------------------------------------- 4. fake data
P = lambda i, n, o, ips_: NS(id=i, name=n, device_owner=o, fixed_ips=[{'subnet_id': s, 'ip_address': a} for s, a in ips_])
ports_v4 = [
    P('6f1c2a30-1111-4e2b-9c0d-aaaaaaaaaaaa', 'vm-web-01', 'compute:nova', [('s4', '10.0.0.254')]),
    P('6f1c2a30-2222-4e2b-9c0d-bbbbbbbbbbbb', '', 'network:router_interface', [('s4', '10.0.0.253')]),
    P('6f1c2a30-3333-4e2b-9c0d-cccccccccccc', '', 'network:dhcp', [('s4', '10.0.0.2')]),      # agent host1
    P('6f1c2a30-4444-4e2b-9c0d-dddddddddddd', '', 'network:dhcp', [('s4', '10.0.0.3')]),      # agent host2
]
occ = build_occupied(ports_v4)
# gateway .253 here (router port) + explicit gateway marker; pool .2-.250 (pool end < last usable .254)
occ['s4'][int(ipaddress.ip_address('10.0.0.1'))] = {'kind': GATEWAY}
ranges = [(int(ipaddress.ip_address('10.0.0.2')), int(ipaddress.ip_address('10.0.0.250')))]
entries = []
for dp in ports_v4[2:]:
    self_ip = int(ipaddress.ip_address(dp.fixed_ips[0]['ip_address']))
    target, skipped = pick('10.0.0.0/24', ranges, occ['s4'], self_ip=self_ip)
    occ['s4'][target] = {'kind': PLANNED, 'port_id': dp.id, 'port_name': '', 'device_owner': 'network:dhcp'}
    entries.append({'project_name': 'project-a', 'project_id': 'p', 'network_name': '', 'network_id': '11111111-2222-3333-4444-555555555555',
                    'port_name': '', 'port_id': dp.id,
                    'changes': [{'subnet_id': 's4', 'subnet_name': 'sub-v4', 'old': dp.fixed_ips[0]['ip_address'],
                                 'new': str(ipaddress.ip_address(target)), 'skipped': skipped}]})
# IPv6 stateful, target = pool end (nothing skipped)
r6 = [(int(ipaddress.ip_address('2001:db8::2')), int(ipaddress.ip_address('2001:db8::ffff:ffff:ffff:ffff')))]
t6, sk6 = pick('2001:db8::/64', r6, {})
entries.append({'project_name': 'project-a', 'project_id': 'p', 'network_name': 'net-v6', 'network_id': 'n6', 'port_name': '', 'port_id': '6f1c2a30-5555-4e2b-9c0d-eeeeeeeeeeee',
                'changes': [{'subnet_id': 's6', 'subnet_name': 'sub-v6', 'old': '2001:db8::2', 'new': str(ipaddress.ip_address(t6)), 'skipped': sk6}]})
# IPv6 where top 2 are used
occ6 = {int(ipaddress.ip_address('2001:db8:1::ffff:ffff:ffff:ffff')): {'kind': 'port', 'port_id': '6f1c2a30-6666-4e2b-9c0d-ffffffffffff', 'port_name': 'db-01', 'device_owner': 'compute:nova'},
        int(ipaddress.ip_address('2001:db8:1::ffff:ffff:ffff:fffe')): {'kind': 'port', 'port_id': '6f1c2a30-7777-4e2b-9c0d-000000000000', 'port_name': '', 'device_owner': 'compute:nova'}}
r6b = [(int(ipaddress.ip_address('2001:db8:1::2')), int(ipaddress.ip_address('2001:db8:1::ffff:ffff:ffff:ffff')))]
t6b, sk6b = pick('2001:db8:1::/64', r6b, occ6)
entries.append({'project_name': 'project-b', 'project_id': 'p', 'network_name': 'net-v6b', 'network_id': 'n6b', 'port_name': '', 'port_id': '6f1c2a30-8888-4e2b-9c0d-111111111111',
                'changes': [{'subnet_id': 's6b', 'subnet_name': '', 'old': '2001:db8:1::5', 'new': str(ipaddress.ip_address(t6b)), 'skipped': sk6b}]})

print('### AFTER: plan table with WHY NOT HIGHER (default --reasons 3)\n')
print_plan_v2(entries, reasons=3)
print('\n### same table with --reasons 6\n')
print_plan_v2(entries, reasons=6)

print('\n### AFTER: preflight error table (stderr), all UUIDs intact, IPs as lists\n')
print_errors([
    {'network': 'net-dual (11111111-1111-1111-1111-111111111111)', 'subnet': 'sub6 (22222222-2222-2222-2222-222222222222)',
     'port': '(unnamed) 33333333-3333-3333-3333-333333333333', 'reason': 'IPv6 mode slaac is not dhcpv6-stateful; use --ip-version 4 to skip'},
    {'network': 'net-two-agents (44444444-4444-4444-4444-444444444444)', 'subnet': 'sub2',
     'port': '(unnamed) 55555555-5555-5555-5555-555555555555',
     'reason': 'fixed_ips drifted: expected 10.5.0.254 / actual 10.5.0.254, 10.6.0.2'},
])
print('\n### AFTER: failure summary printed by execute() on exception\n')
print('FAILED at port 2/4: network=net-two-agents (4444...) subnet=sub2 port=5555... 10.5.0.3 -> 10.5.0.253')
print('       reason: 409 Conflict: IP address 10.5.0.253 already allocated in subnet 2222...')
print('       applied so far : 1 port  (dddddddd-2121... 10.5.0.2 -> 10.5.0.254)')
print('       not applied    : 2 ports (status pending)')
print('       journal        : ./dhcp-ip-journals/dhcp-ip-<tx>.json   rollback: --rollback <journal> -y')
print('\n### journal entry sketch (full detail kept for audit):')
import json
print(json.dumps({'port_id': entries[0]['port_id'], 'before': [{'subnet_id': 's4', 'ip_address': '10.0.0.2'}],
                  'after': [{'subnet_id': 's4', 'ip_address': entries[0]['changes'][0]['new']}],
                  'skipped': {'s4': [{**r, 'ip': str(ipaddress.ip_address(r['ip']))} for r in entries[0]['changes'][0]['skipped']]}}, indent=1)[:900])
