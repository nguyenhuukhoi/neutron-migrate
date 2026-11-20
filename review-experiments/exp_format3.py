"""Design sketch v3 (target rule = subnet's last usable IP by CIDR, walk down to nearest assignable).
- occupied: subnet_id -> {int(ip): owner}; owners: port fixed_ip, allowed_address_pair, gateway, dhcp-plan
- assignable(ip) mirrors neutron/ipam/utils.py:check_subnet_ip for a network:dhcp owner
- walk-down uses a sorted list + bisect: cost = length of the occupied run below 'last', never the CIDR size
- one extra column WHY NOT LAST IP, '-' when target == last IP; journal keeps occupant detail
Fake data only."""
import bisect, ipaddress, json, sys
from collections import defaultdict
from types import SimpleNamespace as NS

# ----------------------------------------------------------------- what Neutron accepts (ipam/utils.py:20-33)
def last_usable(net):
    if net.version == 4 and net.prefixlen <= 30:
        return int(net.broadcast_address) - 1          # broadcast rejected by check_subnet_ip
    return int(net[-1])                                 # /31,/32 and IPv6: last address of the prefix


def first_usable(net):
    if net.version == 4 and net.prefixlen >= 31:
        return int(net.network_address)                 # /31,/32: .network is only rejected when prefixlen <= 30? see note
    return int(net.network_address) + 1                 # v4 network addr / v6 subnet-router anycast rejected


def build_occupied(local_ports, subnets):
    """subnet_id -> {int(ip): owner-record}.  allowed_address_pairs may be host IPs or CIDRs."""
    occ = defaultdict(dict)
    nets = {s.id: ipaddress.ip_network(s.cidr, strict=False) for s in subnets}
    for p in local_ports:
        for f in p.fixed_ips or []:
            occ[f['subnet_id']][int(ipaddress.ip_address(f['ip_address']))] = {
                'kind': 'port', 'port_id': p.id, 'port_name': p.name or '', 'device_owner': p.device_owner}
        for pair in getattr(p, 'allowed_address_pairs', None) or []:
            target = ipaddress.ip_network(pair['ip_address'], strict=False)
            for sid, net in nets.items():
                if target.version != net.version or not target.subnet_of(net):
                    continue
                if target.num_addresses > 256:      # a whole-CIDR pair (e.g. 0.0.0.0/0 or the subnet itself): mark as range
                    occ[sid][('range', int(target[0]), int(target[-1]))] = {'kind': 'aap-range', 'port_id': p.id, 'port_name': p.name or '', 'cidr': str(target)}
                    continue
                for ip in target:
                    occ[sid].setdefault(int(ip), {'kind': 'aap', 'port_id': p.id, 'port_name': p.name or '', 'device_owner': p.device_owner})
    for s in subnets:
        if s.gateway_ip:
            occ[s.id].setdefault(int(ipaddress.ip_address(s.gateway_ip)), {'kind': 'gateway'})
    return occ


def pick(net, occ, self_ip=None):
    """Highest assignable address in the CIDR. Idempotent: returns self_ip if nothing better exists.
    Walk-down over a sorted int list: iterations = size of the contiguous occupied run under 'last'."""
    ranges = [v for k, v in occ.items() if isinstance(k, tuple)]
    taken = sorted(k for k in occ if not isinstance(k, tuple))
    lo = first_usable(net)
    c = last_usable(net)
    while c >= lo:
        if c == self_ip:
            return c
        blocked = False
        for (_, a, b), _rec in ((k, v) for k, v in occ.items() if isinstance(k, tuple)):
            if a <= c <= b:
                c = a - 1; blocked = True; break
        if blocked:
            continue
        i = bisect.bisect_right(taken, c) - 1
        if i < 0 or taken[i] != c:
            return c
        # skip the whole contiguous occupied run ending at c in one go
        j = i
        while j > 0 and taken[j - 1] == taken[j] - 1:
            j -= 1
        c = taken[j] - 1
    return None


def why_not_last(net, occ, target):
    last = last_usable(net)
    if target == last:
        return '-'
    ip = str(ipaddress.ip_address(last))
    rec = occ.get(last)
    if rec is None:
        for (_, a, b), r in ((k, v) for k, v in occ.items() if isinstance(k, tuple)):
            if a <= last <= b:
                return f'{ip}: inside allowed_address_pair {r["cidr"]} of port {r["port_name"] or r["port_id"][:8]}'
        return f'{ip}: ?'
    who = (rec.get('port_name') or rec.get('port_id', '')[:8])
    return {'gateway': f'{ip}: gateway',
            'dhcp-plan': f'{ip}: taken by DHCP port {who} in this plan',
            'aap': f'{ip}: allowed_address_pair of port {who} ({rec.get("device_owner")})',
            'port': f'{ip}: used by port {who} ({rec.get("device_owner")})'}[rec['kind']]


# ----------------------------------------------------------------- table printer (full UUIDs, last column free width)
def print_table(headers, rows, stream=sys.stdout):
    w = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]
    fmt = lambda r: '  '.join([str(v).ljust(w[i]) for i, v in enumerate(r[:-1])] + [str(r[-1])]).rstrip()
    print(fmt(headers), file=stream); print('  '.join('-' * x for x in w), file=stream)
    for r in rows: print(fmt(r), file=stream)


# ----------------------------------------------------------------- fake data
P = lambda i, n, o, ips_, aap=None: NS(id=i, name=n, device_owner=o, allowed_address_pairs=aap or [],
                                      fixed_ips=[{'subnet_id': s, 'ip_address': a} for s, a in ips_])
S = lambda i, n, cidr, gw, mode=None: NS(id=i, name=n, cidr=cidr, gateway_ip=gw, ipv6_address_mode=mode)
NET = '11111111-2222-3333-4444-555555555555'
subnets = [
    S('s4a', 'sub-v4-a', '10.0.0.0/24', '10.0.0.1'),       # .254 used by VM
    S('s4b', 'sub-v4-b', '10.1.0.0/24', '10.1.0.254'),     # gateway is last IP (router port holds it)
    S('s4c', 'sub-v4-c', '10.2.0.0/24', '10.2.0.1'),       # .254 = keepalived VIP via allowed_address_pairs
    S('s4d', 'sub-v4-d', '10.3.0.0/24', '10.3.0.1'),       # free -> target == last IP (pool ends at .200, irrelevant now)
    S('s6', 'sub-v6', '2001:db8:1::/64', '2001:db8:1::1', 'dhcpv6-stateful'),  # top addr used by VM
    S('s6b', 'sub-v6-b', '2001:db8:2::/64', '2001:db8:2::1', 'dhcpv6-stateful'),  # free
]
ports = [
    P('6f1c2a30-1111-4e2b-9c0d-aaaaaaaaaaaa', 'vm-web-01', 'compute:nova', [('s4a', '10.0.0.254'), ('s6', '2001:db8:1::ffff:ffff:ffff:ffff')]),
    P('6f1c2a30-9999-4e2b-9c0d-aaaaaaaaaaaa', '', 'network:router_interface', [('s4b', '10.1.0.254')]),
    P('6f1c2a30-7777-4e2b-9c0d-aaaaaaaaaaaa', 'lb-a', 'compute:nova', [('s4c', '10.2.0.10')], aap=[{'ip_address': '10.2.0.254', 'mac_address': 'fa:16:3e:00:00:01'}]),
    P('6f1c2a30-3333-4e2b-9c0d-cccccccccccc', '', 'network:dhcp', [('s4a', '10.0.0.2'), ('s4b', '10.1.0.2'), ('s4c', '10.2.0.2'), ('s4d', '10.3.0.254'), ('s6', '2001:db8:1::2'), ('s6b', '2001:db8:2::2')]),
    P('6f1c2a30-4444-4e2b-9c0d-dddddddddddd', '', 'network:dhcp', [('s4a', '10.0.0.3'), ('s4d', '10.3.0.3'), ('s6', '2001:db8:1::3')]),
]
occ = build_occupied(ports, subnets)
rows, journal = [], []
for dp in [p for p in ports if p.device_owner == 'network:dhcp']:
    j = {'port_id': dp.id, 'before': dp.fixed_ips, 'after': [], 'last_ip_occupant': {}}
    for f in dp.fixed_ips:
        s = next(x for x in subnets if x.id == f['subnet_id'])
        net = ipaddress.ip_network(s.cidr, strict=False)
        self_ip = int(ipaddress.ip_address(f['ip_address']))
        t = pick(net, occ[s.id], self_ip=self_ip)
        why = why_not_last(net, occ[s.id], t)
        j['after'].append({'subnet_id': s.id, 'ip_address': str(ipaddress.ip_address(t))})
        last = last_usable(net)
        if last in occ[s.id]:
            j['last_ip_occupant'][s.id] = {'ip': str(ipaddress.ip_address(last)), **occ[s.id][last]}
        if t != self_ip:
            occ[s.id][t] = {'kind': 'dhcp-plan', 'port_id': dp.id, 'port_name': dp.name, 'device_owner': 'network:dhcp'}
            rows.append(('project-a', NET, s.name, dp.id, f['ip_address'], str(ipaddress.ip_address(t)), why))
        else:
            rows.append(('project-a', NET, s.name, dp.id, f['ip_address'], '(no change)', why))
    journal.append(j)

print('### plan table, target rule = last usable IP of the CIDR\n')
print_table(('PROJECT', 'NETWORK', 'SUBNET', 'PORT', 'CURRENT IP', 'TARGET IP', 'WHY NOT LAST IP'), rows)
print('\n### walk-down cost check: 2^20 contiguous occupied addresses under the top of a /64')
top = int(ipaddress.ip_network('2001:db8:9::/64')[-1])
big = {top - k: {'kind': 'port', 'port_id': 'x', 'port_name': '', 'device_owner': 'compute:nova'} for k in range(2 ** 20)}
import time; t0 = time.perf_counter(); r = pick(ipaddress.ip_network('2001:db8:9::/64'), big); dt = time.perf_counter() - t0
print(f'target={ipaddress.ip_address(r)}  elapsed={dt * 1000:.1f} ms (one run-skip, no per-address loop over the CIDR)')
print('\n### journal entry sketch\n' + json.dumps(journal[0], indent=1)[:700] + ' ...')
