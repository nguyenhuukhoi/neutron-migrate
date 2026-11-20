#!/usr/bin/env python3
"""Neutron DHCP fixed-IP relocation with dry-run, project filters and manual rollback."""
import argparse
import textwrap
import datetime as dt
import ipaddress
import json
import os
from pathlib import Path
import sys
import uuid
from collections import defaultdict



def fixed(port):
    return sorted([{"subnet_id": f["subnet_id"], "ip_address": str(ipaddress.ip_address(f["ip_address"]))} for f in (port.fixed_ips or [])], key=lambda x: (x['subnet_id'], x['ip_address']))


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'w', encoding='utf8') as f:
        json.dump(value, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def resolve_projects(conn, names):
    if not names:
        return None
    projects = list(conn.identity.projects())
    ids = set()
    for name in names:
        matches = [p for p in projects if p.id == name or p.name == name]
        if len(matches) != 1:
            raise ValueError(f'Project {name!r}: not found or ambiguous ({len(matches)} matches)')
        ids.add(matches[0].id)
    return ids


def candidates(subnet):
    network = ipaddress.ip_network(subnet.cidr, strict=False)
    if network.version == 6 and (subnet.ipv6_address_mode or '').lower() != 'dhcpv6-stateful':
        raise ValueError('IPv6 mode is not dhcpv6-stateful (skipped for safety)')
    pools = subnet.allocation_pools or []
    if not pools:
        raise ValueError('No allocation pools')
    ranges = []
    gateway = int(ipaddress.ip_address(subnet.gateway_ip)) if subnet.gateway_ip else None
    for pool in pools:
        a, b = ipaddress.ip_address(pool['start']), ipaddress.ip_address(pool['end'])
        if a.version != network.version or b.version != network.version or a not in network or b not in network or a > b:
            raise ValueError('Invalid allocation pool')
        low, high = int(a), int(b)
        if network.version == 4 and network.prefixlen <= 30:
            low = max(low, int(network.network_address) + 1)
            high = min(high, int(network.broadcast_address) - 1)
        if low <= high:
            ranges.append((low, high))
    return sorted(ranges, key=lambda x: x[1], reverse=True), gateway


def pick(ranges, forbidden):
    # Jump over occupied addresses rather than scanning an entire IPv6 range.
    for low, high in ranges:
        candidate = high
        while candidate >= low:
            if candidate not in forbidden:
                return candidate
            candidate -= 1
    return None



def summarize_ip_changes(entry, restore=False):
    """Yield only changed addresses; never stringify fixed_ips dictionaries."""
    before = {f['subnet_id']: f['ip_address'] for f in entry['before']}
    after = {f['subnet_id']: f['ip_address'] for f in entry['after']}
    for subnet_id in sorted(set(before) | set(after)):
        old = before.get(subnet_id, '-')
        new = after.get(subnet_id, '-')
        if old != new:
            name = (entry.get('subnet_names') or {}).get(subnet_id) or subnet_id
            yield name, (new if restore else old), (old if restore else new)


def print_plan(entries, restore=False):
    """Readably print one line for each changed subnet IP."""
    headers = ('PROJECT', 'NETWORK', 'SUBNET', 'PORT', 'CURRENT IP', 'TARGET IP')
    rows = []
    for entry in entries:
        project = entry.get('project_name') or entry.get('project_id') or '-'
        network = entry.get('network_name') or entry.get('network_id') or '-'
        port = entry.get('port_name') or entry.get('port_id') or '-'
        for subnet, old, new in summarize_ip_changes(entry, restore=restore):
            rows.append((str(project), str(network), str(subnet),
                         str(port), str(old), str(new)))
    if not rows:
        print('No IP changes planned.')
        return
    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(6)]
    # Avoid an unbounded display width when resource names are very long.
    widths[:4] = [min(w, 30) for w in widths[:4]]
    def show(row):
        return '  '.join(str(value)[:widths[i]].ljust(widths[i])
                         for i, value in enumerate(row)).rstrip()
    print(show(headers))
    print('  '.join('-' * width for width in widths))
    for row in rows:
        print(show(row))


def plan_changes(conn, args):
    project_ids = resolve_projects(conn, args.project)
    networks = list(conn.network.networks())
    if args.network:
        wanted = set(args.network)
        matched = defaultdict(set)
        for n in networks:
            for token in wanted:
                if n.id == token or n.name == token:
                    matched[token].add(n.id)
        for token in wanted:
            if len(matched[token]) != 1:
                raise ValueError(f'Network {token!r}: not found or ambiguous')
        ids = set.union(*matched.values())
        networks = [n for n in networks if n.id in ids]
    if project_ids is not None:
        networks = [n for n in networks if n.project_id in project_ids]
    if not networks:
        raise ValueError('No networks match selection')
    network_ids = {n.id for n in networks}
    subnets = {s.id: s for s in conn.network.subnets() if s.network_id in network_ids}
    project_names = {p.id: p.name for p in conn.identity.projects()}
    # Global port snapshot: catches allocated addresses for all projects on selected networks.
    ports = [p for p in conn.network.ports() if p.network_id in network_ids]
    by_network = defaultdict(list)
    for p in ports:
        by_network[p.network_id].append(p)
    result = []
    issues = []
    def label(name, identifier, kind):
        return f'{kind}={name or "<unnamed>"} ({identifier})'

    for n in networks:
        local_ports = by_network[n.id]
        dhcp_ports = sorted([p for p in local_ports if p.device_owner == 'network:dhcp'], key=lambda p: p.id)
        if not dhcp_ports:
            continue
        # Occupied includes every existing allocation, including other DHCP ports.
        occupied = defaultdict(set)
        for p in local_ports:
            for f in fixed(p):
                occupied[f['subnet_id']].add(int(ipaddress.ip_address(f['ip_address'])))
        # All original IPs stay reserved until the entire plan has been executed.
        for p in dhcp_ports:
            before = fixed(p)
            after = [dict(f) for f in before]
            for entry in after:
                s = subnets.get(entry['subnet_id'])
                if s is None:
                    issues.append(f'{label(n.name, n.id, "network")} / {label(p.name, p.id, "port")}: missing subnet {entry["subnet_id"]}')
                    continue
                if args.ip_version and ipaddress.ip_network(s.cidr, strict=False).version != args.ip_version:
                    continue
                if not s.is_dhcp_enabled:
                    issues.append(f'{label(n.name, n.id, "network")} / {label(s.name, s.id, "subnet")}: DHCP disabled')
                    continue
                try:
                    ranges, gateway = candidates(s)
                    forbidden = occupied[s.id] | ({gateway} if gateway is not None else set())
                    target = pick(ranges, forbidden)
                    if target is None:
                        raise ValueError('No free address in allocation pool')
                    entry['ip_address'] = str(ipaddress.ip_address(target))
                    occupied[s.id].add(target)
                except Exception as e:
                    issues.append(f'{label(n.name, n.id, "network")} / {label(s.name, s.id, "subnet")} / {label(p.name, p.id, "port")}: {e}')
            after = sorted(after, key=lambda x: (x['subnet_id'], x['ip_address']))
            if before != after:
                result.append({'network_id': n.id, 'network_name': n.name,
                               'project_id': n.project_id, 'project_name': project_names.get(n.project_id),
                               'port_id': p.id, 'port_name': p.name,
                               'subnet_names': {sid: (subnets[sid].name or sid)
                                                for sid in {f['subnet_id'] for f in before + after}
                                                if sid in subnets},
                               'before': before, 'after': after, 'status': 'pending'})
    return result, issues


def validate(conn, entries, restore=False):
    issues = []
    for entry in entries:
        try:
            p = conn.network.get_port(entry['port_id'])
            expected = entry['after'] if restore else entry['before']
            desired = entry['before'] if restore else entry['after']
            actual = fixed(p)
            if actual == desired:
                continue
            if actual != expected:
                issues.append(f'{p.id}: unexpected current fixed_ips: {actual}')
            if p.device_owner != 'network:dhcp' or p.network_id != entry['network_id']:
                issues.append(f'{p.id}: DHCP owner or network changed')
        except Exception as e:
            issues.append(f'{entry["port_id"]}: {e}')
    return issues


def execute(conn, journal, path, restore=False):
    entries = list(reversed(journal['ports'])) if restore else journal['ports']
    for entry in entries:
        desired = entry['before'] if restore else entry['after']
        expected = entry['after'] if restore else entry['before']
        port_id = entry['port_id']
        try:
            current = fixed(conn.network.get_port(port_id))
            if current == desired:
                entry['status'] = 'restored' if restore else 'applied'
                write_json(path, journal)
                continue
            if current != expected:
                raise RuntimeError('Current fixed_ips changed; refusing overwrite')
            entry['status'] = 'restoring' if restore else 'applying'
            write_json(path, journal)
            conn.network.update_port(port_id, fixed_ips=desired)
            if fixed(conn.network.get_port(port_id)) != desired:
                raise RuntimeError('Post-update verification failed')
            entry['status'] = 'restored' if restore else 'applied'
            write_json(path, journal)
            print(f'{"RESTORED" if restore else "APPLIED"} network={entry.get("network_name") or entry["network_id"]} port={entry.get("port_name") or port_id} ({port_id})')
        except Exception as exc:
            entry['status'] = 'error'
            entry['error'] = str(exc)
            journal['status'] = 'rollback_incomplete' if restore else 'apply_incomplete'
            write_json(path, journal)
            raise RuntimeError(f'{port_id}: {exc}') from exc
    journal['status'] = 'rolled_back' if restore else 'applied'
    write_json(path, journal)


def main():
    examples = textwrap.dedent("""\
    EXAMPLES:
      # Show all options and examples
      python3 change_dhcp_ip.py -h

      # Dry-run (preflight always runs; no writes)
      python3 change_dhcp_ip.py --dry-run
      python3 change_dhcp_ip.py --project project-a --dry-run
      python3 change_dhcp_ip.py --project project-a project-b --dry-run
      python3 change_dhcp_ip.py --project project-a --project project-b --dry-run
      python3 change_dhcp_ip.py --network NETWORK_UUID --dry-run
      python3 change_dhcp_ip.py --network net-a net-b --dry-run
      python3 change_dhcp_ip.py --project project-a project-b --network NETWORK_UUID --dry-run
      python3 change_dhcp_ip.py --ip-version 4 --dry-run
      python3 change_dhcp_ip.py --ip-version 6 --dry-run
      python3 change_dhcp_ip.py --project project-a --ip-version 4 --dry-run

      # Apply (preflight -> journal -> update -> verify)
      python3 change_dhcp_ip.py -y
      python3 change_dhcp_ip.py --project project-a -y
      python3 change_dhcp_ip.py --project project-a project-b -y
      python3 change_dhcp_ip.py --network NETWORK_UUID --ip-version 6 -y
      python3 change_dhcp_ip.py --project project-a --journal-dir ./backups -y

      # Manual rollback (never automatic)
      python3 change_dhcp_ip.py --rollback ./dhcp-ip-journals/FILE.json --dry-run
      python3 change_dhcp_ip.py --rollback ./dhcp-ip-journals/FILE.json -y

      # Select cloud from clouds.yaml
      python3 change_dhcp_ip.py --cloud production --project project-a --dry-run

    NOTES:
      * Exactly one explicit mode is required: --dry-run or -y (apply).
      * Preflight runs in both modes, including rollback preview/apply.
      * Project/network filters accept names or UUIDs; ambiguous names fail.
      * IPv4 and stateful DHCPv6 only; target is highest free allocation-pool IP.
      * -y does not automatically roll back on failure; use --rollback -y.
      * --rollback cannot be combined with --project/--network/--ip-version.
    """)
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=examples,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('--cloud')
    parser.add_argument('--project', nargs='+', action='append', metavar='PROJECT', help='One or more project names/UUIDs (repeatable)')
    parser.add_argument('--network', nargs='+', action='append', metavar='NETWORK', help='One or more network names/UUIDs')
    parser.add_argument('--ip-version', type=int, choices=(4, 6))
    parser.add_argument('--rollback', metavar='JOURNAL.json', help='Manual rollback; requires --dry-run for preview or -y for execution')
    parser.add_argument('--journal-dir', default='./dhcp-ip-journals')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--dry-run', action='store_true', help='Preflight and preview only; no writes')
    mode.add_argument('-y', '--yes', action='store_true', help='Preflight and apply changes (or rollback)')
    args = parser.parse_args()
    args.project = [x for group in (args.project or []) for x in group]
    args.network = [x for group in (args.network or []) for x in group]
    if args.rollback and (args.project or args.network or args.ip_version):
        parser.error('--rollback cannot be combined with selection filters')
    import openstack
    conn = openstack.connect(cloud=args.cloud) if args.cloud else openstack.connect()
    if args.rollback:
        path = Path(args.rollback)
        journal = json.loads(path.read_text(encoding='utf8'))
        if journal.get('schema') != 1 or not isinstance(journal.get('ports'), list):
            raise ValueError('Invalid journal schema')
        if journal.get('status') == 'rolled_back':
            print('Already rolled back')
            return 0
        entries = journal['ports']
        issues = validate(conn, entries, restore=True)
        print(f'ROLLBACK: {len(entries)} ports; issues: {len(issues)}')
        print_plan(entries, restore=True)
        for i in issues:
            print('ERROR:', i, file=sys.stderr)
        if issues:
            return 1
        if args.yes:
            execute(conn, journal, path, restore=True)
        return 0

    entries, issues = plan_changes(conn, args)
    issues.extend(validate(conn, entries))
    print(f'PREFLIGHT: {len(entries)} ports to change; issues: {len(issues)}')
    print_plan(entries)
    for issue in issues:
        print('ERROR:', issue, file=sys.stderr)
    if issues:
        print('STOP: preflight failed; nothing modified')
        return 1
    if not args.yes:
        print('DRY-RUN: no changes made')
        return 0
    if not entries:
        print('Nothing to update')
        return 0
    journal = {'schema': 1, 'transaction_id': str(uuid.uuid4()), 'created_at': dt.datetime.now(dt.timezone.utc).isoformat(),
               'status': 'in_progress', 'ports': entries}
    path = Path(args.journal_dir) / f"dhcp-ip-{journal['transaction_id']}.json"
    write_json(path, journal)
    print(f'Journal: {path}')
    # No automatic rollback. Only --rollback -y restores old addresses.
    execute(conn, journal, path)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:
        print(f'FAILED: {e}', file=sys.stderr)
        sys.exit(1)
