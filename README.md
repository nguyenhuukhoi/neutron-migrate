# neutron-migrate

Two-step helper for moving workloads from an **ML2/OVS + neutron-dhcp-agent** cloud to an
**ML2/OVN** cloud that shares the same provider VLANs (same physical L2):

| Step | Subcommand | Cloud | What it does |
|---|---|---|---|
| 1 | `neutron-migrate dhcp-move` | source (OVS) | Moves the IPv4 address of every DHCP-agent port to the last (or nearest free) address of its subnet, then forces each agent to re-plumb the port (remove/add network, one agent at a time). This frees the low addresses on the shared L2. |
| 2 | `neutron-migrate net-sync` | source -> dest (OVN) | Creates the same provider networks and IPv4 subnets on the dest cloud. The dest allocation pool is **exactly one address** `X` (the OVN metadata port IP, normally `network+4`), so dest IPAM can never hand out an address that is alive on the source side. |

Design documents: [DESIGN-V2.md](DESIGN-V2.md) (dhcp-move), [DESIGN-NETSYNC.md](DESIGN-NETSYNC.md) (net-sync).
IPv4 by default: IPv6 subnets are skipped with a warning and their addresses are left untouched.
Opt in with `--include-ipv6` on either subcommand; see [IPv6 support](#ipv6-support-opt-in).

## Install

Python >= 3.10. Runtime dependencies: `openstacksdk`, `PyYAML`. `bash` is needed to read rc files
(run it on the Linux deployment node).

| Path | Content |
|---|---|
| `/opt/neutron-migrate` | source code (git clone) |
| `/opt/neutron-migrate-venv` | Python venv; the command is `/opt/neutron-migrate-venv/bin/neutron-migrate` |

Every example in this README uses these paths. Run as root (or a user that can write to `/opt`).

On Ubuntu, `python3 -m venv` needs `python3-venv`, and a fresh node may not have `git`:

```bash
apt-get update
apt-get install -y python3-venv git
```

Install:

```bash
git clone https://github.com/nguyenhuukhoi/neutron-migrate.git /opt/neutron-migrate
python3 -m venv /opt/neutron-migrate-venv
/opt/neutron-migrate-venv/bin/pip install /opt/neutron-migrate      # installs the neutron-migrate command
/opt/neutron-migrate-venv/bin/neutron-migrate --help
```

Upgrade to the latest `main` (the version number does not change between fixes, so force the reinstall;
`--no-deps` keeps the installed openstacksdk/PyYAML):

```bash
git -C /opt/neutron-migrate pull
/opt/neutron-migrate-venv/bin/pip install --force-reinstall --no-deps /opt/neutron-migrate
```

## Credentials (rc files)

Credentials come from an OpenStack rc file (`--src-rc`, `--dst-rc`) or, for the source cloud only,
from `OS_*` variables already exported in the shell. `clouds.yaml` is never read.

The rc file is sourced by `bash` (`set -a; source FILE; env -0`) with stdin closed and a scrubbed
environment; only `OS_*` variables are kept. A kolla-ansible `admin-openrc.sh` works as is:

```bash
export OS_PROJECT_DOMAIN_NAME='Default'
export OS_USER_DOMAIN_NAME='Default'
export OS_PROJECT_NAME='admin'
export OS_USERNAME='admin'
export OS_PASSWORD='...'
export OS_AUTH_URL='http://192.0.2.10:5000'
export OS_INTERFACE='internal'
export OS_IDENTITY_API_VERSION='3'
export OS_REGION_NAME='RegionOne'
export OS_AUTH_PLUGIN='password'
```

| Variable | Required |
|---|---|
| `OS_AUTH_URL` | yes |
| `OS_USERNAME` + `OS_PASSWORD` (or `OS_TOKEN`, or `OS_APPLICATION_CREDENTIAL_ID`/`_NAME` + `_SECRET`) | yes |
| `OS_PROJECT_NAME` or `OS_PROJECT_ID` | yes (password/token) |
| `OS_USER_DOMAIN_NAME`/`_ID`, `OS_PROJECT_DOMAIN_NAME`/`_ID` | yes (password) |
| `OS_REGION_NAME`, `OS_INTERFACE`/`OS_ENDPOINT_TYPE`, `OS_CACERT`, `OS_INSECURE`, `OS_AUTH_TYPE`/`OS_AUTH_PLUGIN` | optional |

* An rc file that asks for the password (`read -sr OS_PASSWORD_INPUT`, devstack style): on a terminal
  the tool asks with `getpass`; without a terminal it exits 2 with `rc prompts for password; export OS_PASSWORD`
  (also when the terminal is at EOF or the answer is empty). An exported `OS_PASSWORD` is used when the rc
  file leaves it empty.
* Admin credentials are required (agent, `dhcp-agents` and `fixed_ips` APIs are admin-only). Any 403 before
  the apply starts is a preflight ERROR (`admin credentials required on ...`, exit 3). Non-admin users often
  get filtered answers instead of a 403, which are treated the same way: an empty `GET /agents` (no DHCP agent
  for dhcp-move, no agent at all for net-sync) and source networks whose `provider:*` attributes are all null.
* Passwords, tokens and application-credential secrets are never printed, logged or written to journals;
  SDK error messages are scrubbed before printing.

## dhcp-move (step 1, source cloud)

```bash
# preview (always first)
/opt/neutron-migrate-venv/bin/neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --network vlan100-net --dry-run

# apply, 10 s pause between ports
/opt/neutron-migrate-venv/bin/neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --network vlan100-net --pause 10 -y

# all networks of a project, keep the top 5 addresses for HSRP/VIPs outside Neutron
/opt/neutron-migrate-venv/bin/neutron-migrate dhcp-move --project proj-a --exclude 10.100.0.250-10.100.0.254 -y

# with a data-plane check after each port
/opt/neutron-migrate-venv/bin/neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --network vlan100-net -y \
  --verify-cmd 'ssh {host} sudo ip netns exec qdhcp-{network_id} ip -br addr show | grep -wq {ip}'
```

Target address rule: the last usable address of the subnet CIDR (`/24` -> `.254`, `/31` -> last, `/32`
skipped), walking down to the nearest address that is not the network/broadcast address, the gateway,
a fixed IP of any port, inside an `allowed_address_pairs` entry (IP or CIDR) of any port, already
planned for another DHCP port, or `--exclude`d. An `allowed_address_pairs` entry whose CIDR covers the
whole subnet (e.g. `0.0.0.0/0`) is a preflight ERROR: change that port's pairs to specific IPs and rerun.
Allocation pools are ignored (Neutron accepts an
explicit fixed IP outside the pool). A port already at its best address is left alone, so a second
run plans nothing. The plan table explains the choice:

```
PROJECT  NETWORK  SUBNET     PORT                                  AGENT  CURRENT IP  TARGET IP   WHY NOT LAST IP
admin    net-a    sub-net-a  241a4a25-4bf9-4b89-a767-efc4e043b387  net1   10.0.0.2    10.0.0.253  10.0.0.254: used by port vm-web-01 (compute:nova)
admin    net-a    sub-net-a  6df4a21a-6070-4b64-a43a-77631230ade1  net2   10.0.0.3    10.0.0.252  10.0.0.254: used by port vm-web-01 (compute:nova)
PLAN: 2 ports to change, 0 skipped, 1 warnings
```

Per port (one at a time, `--pause` between ports):

| Step | API | Notes |
|---|---|---|
| P1 | `PUT /ports/{id}` fixed_ips with `If-Match: revision_number` | journal `ip_updated` is written **before** the call; a 409 replans once |
| P2 | `DELETE /agents/{agent}/dhcp-networks/{net}` | port becomes `reserved_dhcp_port`, dnsmasq + namespace removed |
| P3 | `POST /agents/{agent}/dhcp-networks` | refused if another agent started hosting the network meanwhile; 409 for the same agent = already re-added by the scheduler (success) |
| P4 | poll every 2 s up to `--agent-timeout` | device_id/binding host of the agent, `ACTIVE`, fixed_ips = target, agent hosting, no reserved port; optional `--verify-cmd` |

Preflight (dry-run and apply, ERROR = exit 3, nothing changed): admin credentials, selection
(`--network` names are resolved after `--project` filtering), network `admin_state_up`, routed networks,
stale `reserved_dhcp_port` ports, orphan DHCP ports, DHCP agents alive/admin-up/recent heartbeat
(`--heartbeat-max-age`), two DHCP agents with the same short hostname,
single-agent networks (WARN: DHCP gap), flat/vlan networks (WARN: consider `--exclude`), IPv6 (WARN, skipped).
The dry-run also prints an `IMPACT` line per subnet (VM count, isolated subnet / DNS hints, lease renew time).

| Option | Default | |
|---|---|---|
| `--dry-run` / `-y` | required (one) | preview / apply |
| `--include-ipv6` | off | also relocate stateful DHCPv6 addresses; preserve SLAAC/stateless addresses |
| `--src-rc FILE` | `OS_*` from env | |
| `--project NAME\|ID`, `--network NAME\|ID` | at least one | repeatable |
| `--exclude IP\|CIDR\|A-B` | none | repeatable |
| `--pause SECONDS` | 5 | between two ports |
| `--agent-timeout SECONDS` | 120 | P4: wait for the agent to re-adopt the port and verify |
| `--down-timeout SECONDS` | 15 | P2: wait for the port to go DOWN after remove; on timeout WARN and continue with add |
| `--heartbeat-max-age SECONDS` | 75 | preflight: max age of a DHCP agent heartbeat |
| `--verify-cmd TEMPLATE`, `--verify-timeout` | none, 30 | placeholders `{host} {network_id} {port_id} {ip} {ips}` (values shell-quoted) |
| `--journal-dir DIR` | `./journals` | |
| `--rollback JOURNAL` | | cannot be combined with selection options |

## net-sync (step 2, source -> dest OVN)

`net-sync` runs step 1 itself: before it creates anything on dest, it relocates the DHCP-agent ports
(IPv4) of every network it is about to create, then creates the dest networks/subnets. You do not have to
run `dhcp-move` first. Design: [DESIGN-NETSYNC-DHCPMOVE.md](DESIGN-NETSYNC-DHCPMOVE.md).

| Phase | Cloud | What |
|---|---|---|
| preflight | both | every check of both steps; any ERROR -> exit 3, nothing changed on either cloud |
| dry-run | - | `DHCP-MOVE PLAN` (source ports to relocate) then `PLAN` (dest networks to create) |
| quota | dest | `--auto-quota` raises before any source change |
| relocate | source | each DHCP port to the top of its subnet, one port at a time (2-3 agents: `.254`, `.253`, `.252`) |
| create | dest | network + subnets, metadata IP `X` recomputed from the live source |

* Only **VLAN** networks are synced. Any other type (vxlan, geneve, flat, ...) is listed as
  `skip (not vlan)` with a WARN and does not stop the run.
* A network that already exists on dest (same VLAN and CIDRs) is skipped entirely: its source DHCP ports
  are not relocated and its dest metadata IP/pool is only reported (INFO; WARN if the pool has more than
  one address). Exception: if that dest metadata IP is alive on the source (a fixed IP, an allowed address
  pair or the gateway of the source subnet), it is a duplicate IP on the shared VLAN: ERROR, nothing changed.
* `X` is computed as if the DHCP ports were already at their targets: with DHCP ports at `.4 .5 .6`
  today, the dry-run shows `X = .4`, because those ports will move to `.252-.254` first.
* The DHCP timing options of `dhcp-move` (`--pause`, `--agent-timeout`, `--down-timeout`,
  `--heartbeat-max-age`, `--verify-cmd`, `--verify-timeout`) also apply to `net-sync`.
* The relocation is recorded in a `dhcp-move-*.json` journal owned by the `net-sync` journal. A crash at any
  point is resumed by rerunning the same `net-sync` command. A standalone `dhcp-move` on those networks is
  refused until the `net-sync` run finishes or is rolled back.
* `net-sync --rollback` deletes what it created on dest, then moves the DHCP ports back (needs source
  credentials: `--src-rc` or `OS_*`).

```bash
/opt/neutron-migrate-venv/bin/neutron-migrate net-sync --src-rc /etc/kolla/admin-openrc.sh --dst-rc /root/dst-openrc.sh \
  --network vlan100-net --dry-run
/opt/neutron-migrate-venv/bin/neutron-migrate net-sync --src-rc /etc/kolla/admin-openrc.sh --dst-rc /root/dst-openrc.sh \
  --project proj-a --project-map map.yaml -y
```

* Dest network: same name, `provider:network_type`, `provider:segmentation_id`, `--dst-physnet`
  (default `physnet1`), `shared`, `router:external`, `admin_state_up`, `mtu`, `port_security_enabled`,
  description, tags + `netsync:src=<source id>`; `vlan_transparent` and `dns_domain` when supported.
  Tags are never sent in the POST (kolla 2026.1 lists `tag-creation` but rejects `tags` in POST): each
  network/subnet is created bare and tagged right after with `PUT .../tags`.
  If the dest rejects the first create (e.g. `dest rejected mtu ...`), nothing exists on dest: the run exits 3,
  the journal is marked `aborted` (nothing to roll back) and the same command can be rerun after the fix.
* Dest subnet (IPv4): name, CIDR, `gateway_ip` (also `null`), DNS servers, host routes, service types,
  description, `enable_dhcp`, tags + `netsync:src=<source subnet id>`, and
  `allocation_pools = [{start: X, end: X}]` (also when DHCP is disabled).
* `X` (metadata IP) = first free address walking up from `network + 1 + --metadata-skip-first` (default 3,
  i.e. `.4`), skipping the gateway, every fixed IP and allowed address pair of the source network's ports,
  every dest port of the dest network, and `--exclude`. Column `WHY NOT FIRST IP` explains a different choice.
  An allowed address pair covering the whole subnet (source or dest port) is a preflight ERROR.
* The dest must look like ML2/OVN: an alive `OVN Controller agent` or `OVN Controller Gateway agent`
  (otherwise WARN, verify checks only the pool), plus an `OVN Metadata agent` / `OVN Neutron agent` for the
  metadata port (otherwise WARN). A host route whose nexthop is a source DHCP/router port is a WARN.
* Dest already has the same VLAN with the same IPv4 CIDRs -> `skip (match)` (current metadata IP and pool
  are reported, never changed or checked). Same VLAN with other CIDRs, or a source CIDR on another dest VLAN
  -> ERROR.
* Dest project = same name (same domain name when the source domain is not `Default`), or from
  `--project-map`:

```yaml
# map.yaml: source project (name or ID): dest project (name or ID)
proj-a: proj-a-dst
5c0f7b2f6e1d4c4f9e5c3a1b2d3e4f50: ops
```

### Selecting source projects and mapping destination projects

`--project proj-a` selects networks owned by **proj-a on the source cloud**. It accepts a project
name or UUID and can be repeated. `--project-map` changes which destination project owns the newly
created networks/subnets; it does **not** select source projects or create destination projects.
Every destination project must already exist. Credentials in `--dst-rc` must have permission to
create resources for those projects; they need not belong to a user named after the mapped project.

For example, to sync source `proj-a` into destination `proj-a-new`, save `/root/project-map.yaml`:

```yaml
proj-a: proj-a-new
```

Preview the mapping and planned resources first:

```bash
/opt/neutron-migrate-venv/bin/neutron-migrate net-sync \
  --src-rc /etc/kolla/admin-openrc.sh \
  --dst-rc /root/dst-openrc.sh \
  --project proj-a \
  --project-map /root/project-map.yaml \
  --dry-run
```

To apply the reviewed plan, run the same command with `-y` instead of `--dry-run`.
For multiple projects, add mappings such as `proj-b: proj-b-new` and select them with
`--project proj-a --project proj-b`. Both YAML keys (source) and values (destination) accept names
or UUIDs; use UUIDs when names are ambiguous across domains. Projects without an explicit mapping
fall back to matching the source project name (and domain name for non-Default source domains).

### Destination quota checks

Dry-run and apply planning read destination quota details **per mapped destination project** for
entries planned as `create`: one network, its planned subnets (including opted-in IPv6), and one estimated OVN metadata
port per network. Matched networks marked `skip` are not counted as new resources.

If `used + reserved + planned > limit`, the tool prints an **ERROR**, for example:

```text
dest quota network of project <dest-project-id>: used 1 + reserved 1 + 1 to create > limit 2
```

Insufficient quota blocks both dry-run and apply with exit 3, before any resources are created.
With `--auto-quota`, dry-run shows the increases needed and apply raises the destination
project's network, subnet, and port limits before creating resources. The original limits
and requested values are recorded in the journal. Successful sync keeps the raised limits.
If apply fails, the tool restores limits when current usage fits the old limits; an explicit
`--rollback` retries restoration after deleting the resources created by this journal.
The tool refuses to overwrite quota values changed outside the journal. Review any
`quota restore pending` message and rerun rollback after resolving the reported condition.
Failure to read quota, a missing/invalid limit, or invalid usage details also blocks the run.
Negative limits are treated as unlimited; an omitted `reserved` field is treated as zero.
Exactly enough capacity is accepted. Increase the destination project's quota or free capacity before
rerunning. The check does not reserve capacity, so Neutron can still reject creation if another
operation consumes quota after planning.

| Option | Default | |
|---|---|---|
| `--dry-run` / `-y` | required (one) | |
| `--include-ipv6` | off | also sync IPv6 subnets/modes with empty allocation pools |
| `--auto-quota` | off | raise destination project network, subnet, and port quotas as needed |
| `--src-rc FILE` | `OS_*` from env | |
| `--dst-rc FILE` | **required** | must not point to the same `OS_AUTH_URL` as the source |
| `--project`, `--network` | at least one | source selection |
| `--project-map FILE.yaml` | none | |
| `--dst-physnet NAME` | `physnet1` | |
| `--metadata-skip-first N` | 3 | |
| `--exclude IP\|CIDR\|A-B` | none | |
| `--journal-dir`, `--rollback JOURNAL` | as dhcp-move | |

After apply the tool prints the manual OVN checks, e.g.
`docker exec ovn_northd ovn-nbctl --no-leader-only find DHCP_Options external_ids:subnet_id=<dest subnet>`.

For DHCP-enabled IPv4 subnets, the dest pool is a single address already used by the metadata port, so dest IPAM has nothing left to
hand out: a VM or port created on the dest network **must** get an explicit fixed IP
(`openstack server create --nic net-id=<net>,v4-fixed-ip=<ip>` or a pre-created port), otherwise Neutron
answers `No more IP addresses available` / Nova `NoMoreFixedIps`.
For DHCP-disabled IPv4 subnets, net-sync clears the bootstrap allocation pool after creation; those
subnets also require explicit fixed IPs.

The OVN metadata port is a `localport`:
it never answers ARP on the wire, so check it with `ip netns exec ovnmeta-<net> ip -br addr` on a dest
compute, not with `arping` from a source VM.

**DNS after migration.** If a source subnet has no `dns_nameservers`, source VMs use the DHCP port IPs as DNS
(dnsmasq), but dest OVN hands out its own default: ml2 `[ovn] dns_servers`, or else the neutron-server host's
`resolv.conf` (seen on the lab: `dns_server={127.0.0.53}`, i.e. no working DNS for VMs). net-sync warns per
such subnet (also in `--dry-run`). Set `dns_nameservers` on the source subnet before syncing, or configure
`[ovn] dns_servers` on the dest.

## IPv6 support (opt-in)

Add `--include-ipv6` to either command to process IPv6 as well as IPv4. Modes are detected from
`enable_dhcp`, `ipv6_address_mode` and `ipv6_ra_mode`; no manual mode argument is needed.
Without the flag, IPv6 remains skipped. IPv6-only and dual-stack networks are supported by the
local planner and tests. Live lab results and remaining limits are in
[LAB-TEST-IPV6-20261203.md](LAB-TEST-IPV6-20261203.md).

```bash
/opt/neutron-migrate-venv/bin/neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh \
  --project proj-a --include-ipv6 --dry-run

/opt/neutron-migrate-venv/bin/neutron-migrate net-sync --src-rc /etc/kolla/admin-openrc.sh \
  --dst-rc /root/dst-openrc.sh --project proj-a \
  --project-map /root/project-map.yaml --include-ipv6 --dry-run
```

Review the plan and warnings, then replace `--dry-run` with `-y` to apply.

| Detected IPv6 mode | `dhcp-move --include-ipv6` | `net-sync --include-ipv6` |
|---|---|---|
| `dhcpv6-stateful` | Move DHCP-port IPv6 addresses to the highest available addresses; cycle agents and verify | Copy subnet and modes; empty allocation pool requires explicit fixed IPv6 addresses for workload ports |
| `slaac` / `dhcpv6-stateless` | Preserve auto-addressed IPv6, report why relocation is unnecessary | Copy subnet and modes with empty pool; warn that automatic addressing bypasses allocation pools |
| Modes unset | DHCP enabled: preflight ERROR because relocation mode is ambiguous; DHCP disabled: preserve | Preserve unset modes and DHCP flag; empty pool, explicit fixed IPs |
| Inconsistent RA/address modes | Preflight ERROR | Preflight ERROR |

IPv6 has no broadcast address: relocation may use the last address of the prefix, excluding the
network address, gateway, occupied fixed IPs, allowed-address-pair ranges and `--exclude` ranges.
Host prefixes (`/128`) are skipped. The planner jumps over occupied ranges instead of scanning a `/64`.
`--exclude` accepts IPv4 or IPv6 IPs, CIDRs and same-family `A-B` ranges, for example
`--exclude 2001:db8:100::ffff`. IPv4 exclusions never affect IPv6 and vice versa.

**Final IPv6 destination pools are empty (`[]`).** Neutron on the lab interprets an empty pool at
subnet creation as a request for default pools. The tool therefore creates with one free bootstrap IP
(chosen against source/dest fixed IPs, allowed address pairs, gateway and exclusions), updates that
singleton pool to initialize metadata allocation, then clears the pool with a second update.
OVN may retain a fixed IPv6 address on its metadata port (an automatic address for SLAAC/stateless).
Interrupted bootstrap updates are journaled and resumable. The tool verifies the final empty pool,
DHCP flag, IP version and copied modes. Existing matched networks are not modified; a mismatched
IPv6 DHCP/RA mode is an ERROR. An already synced IPv4-only network needs its missing IPv6 subnets
handled separately: this tool refuses a CIDR-set mismatch instead of silently extending that network.

SLAAC/stateless can still generate addresses with an empty pool. Preserve workload MAC addresses
when retaining their auto-generated IPv6 addresses and check for conflicts on the shared L2.
Routers and router interfaces are not copied: retain/provide the RA source and verify default routes,
DHCPv6, DNS and connectivity. Networks with IPv6 require MTU >= 1280. `dhcp-move --verify-cmd`
receives both families in `{ips}` (`{ip}` is the first address); use a check that validates every target.

Resume with the same `--include-ipv6` setting; changing it while a journal is incomplete is refused.
Rollback uses the journal's addresses/subnets and needs no IPv6 flag. Quota checks include IPv6 subnets.
If a DHCP agent has not yet allocated its stateful IPv6 address after subnet creation, preflight stops
instead of reporting a successful relocation that missed that subnet; wait for subnet resync and rerun.

Behavior references: [Neutron IPv6 modes](https://docs.openstack.org/neutron/latest/admin/config-ipv6.html),
[OVN metadata allocation](https://github.com/openstack/neutron/blob/stable/2026.1/neutron/plugins/ml2/drivers/ovn/mech_driver/ovsdb/ovn_client.py)
and [Neutron IPAM boundaries](https://github.com/openstack/neutron/blob/stable/2026.1/neutron/ipam/utils.py).

## Journals, rerun and rollback

Every apply writes a journal (`<journal-dir>/<tool>-<transaction id>.json`, schema 2, mode 0600, atomic
replace). A lock file `<journal-dir>/.lock` prevents two runs at once.

* **Rerun = continue.** If a run stops (error, Ctrl-C, crash), run the **same command** again: an
  incomplete journal is resumed from the step it reached (after reconciling with the live state) when all
  of its networks are in the current selection and the cloud identity and `--exclude` are the same (net-sync
  also: dest cloud, `--metadata-skip-first`, `--dst-physnet`, project map). Selected networks that are not
  in the journal are listed as INFO and left for the next run. A selection that does not cover the journal
  is refused (exit 3) and the message names the journal. The `DHCP gap ... API-observed` figure is only
  printed when the agent was removed in the current run; a rerun that only re-adds/verifies says the gap
  was not measured. The `FAILED` block prints the exact `continue` and
  `rollback` commands; `<- RERUN NOW` marks the state where the DB already has the new IP but dnsmasq
  still serves the old one.
* **Rollback is manual**, newest change first:

```bash
/opt/neutron-migrate-venv/bin/neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --rollback ./journals/dhcp-move-<tx>.json --dry-run
/opt/neutron-migrate-venv/bin/neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --rollback ./journals/dhcp-move-<tx>.json -y
/opt/neutron-migrate-venv/bin/neutron-migrate net-sync --dst-rc /root/dst-openrc.sh --rollback ./journals/net-sync-<tx>.json -y
```

  dhcp-move rollback puts the old addresses back and cycles each agent again (the preview shows the live
  current IP; it refuses if an old address is now claimed by another port's fixed IP or allowed address pair). An entry whose apply PUT never
  reached Neutron is marked restored without an agent cycle. net-sync rollback deletes only
  networks/subnets carrying its `netsync:src=` tag, subnets first; it is refused (exit 3, journal unchanged)
  while a network has ports other than `network:distributed`/`network:dhcp`, and becomes
  `rollback_incomplete` (exit 5) after a partial delete or while a quota restore is pending. Pre-existing
  (matched) networks are skipped. When resuming net-sync, an untagged destination network is never
  adopted automatically. Verify its exact ID and ownership before manually adding
  `netsync:src=<source id>`; then rerun the command. Leave unrelated VLAN conflicts unchanged.
  A relative journal name is also looked up in `--journal-dir`. Only schema-2 journals are accepted.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | dry-run / apply / rollback finished, or nothing to do |
| 1 | unexpected error (traceback on stderr, secrets scrubbed) |
| 2 | bad arguments, rc file missing variables / prompting without a terminal, journal schema not 2 or missing keys, lock held |
| 3 | preflight ERROR (incl. any 403 before apply, refused rollback, dest rejecting the first net-sync create) - nothing was changed |
| 4 | apply incomplete - journal `apply_incomplete`, rerun the same command |
| 5 | rollback incomplete - journal `rollback_incomplete`, rerun the rollback command |

All output goes to stdout in order; stderr is used only for the exit-1 traceback. Read-only API calls are
retried up to 3 times on HTTP 5xx / connection errors; writes are never retried. If `bash` fails while
sourcing an rc file, its stderr (secrets scrubbed) is part of the exit-2 message.

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
```

Unit tests use an in-memory fake Neutron/Keystone (`tests/fake_cloud.py`); nothing touches a real cloud.
The rc tests run a real `bash` (skipped if none is found).
