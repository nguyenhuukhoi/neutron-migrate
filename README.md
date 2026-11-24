# neutron-migrate

Two-step helper for moving workloads from an **ML2/OVS + neutron-dhcp-agent** cloud to an
**ML2/OVN** cloud that shares the same provider VLANs (same physical L2):

| Step | Subcommand | Cloud | What it does |
|---|---|---|---|
| 1 | `neutron-migrate dhcp-move` | source (OVS) | Moves the IPv4 address of every DHCP-agent port to the last (or nearest free) address of its subnet, then forces each agent to re-plumb the port (remove/add network, one agent at a time). This frees the low addresses on the shared L2. |
| 2 | `neutron-migrate net-sync` | source -> dest (OVN) | Creates the same provider networks and IPv4 subnets on the dest cloud. The dest allocation pool is **exactly one address** `X` (the OVN metadata port IP, normally `network+4`), so dest IPAM can never hand out an address that is alive on the source side. |

Design documents: [DESIGN-V2.md](DESIGN-V2.md) (dhcp-move), [DESIGN-NETSYNC.md](DESIGN-NETSYNC.md) (net-sync).
IPv4 only: IPv6 subnets are skipped with a warning and their addresses are left untouched.

## Install

Python >= 3.10. Runtime dependencies: `openstacksdk`, `PyYAML`. `bash` is needed to read rc files
(run it on the Linux deployment node).

```bash
python3 -m venv ~/neutron-migrate-venv
~/neutron-migrate-venv/bin/pip install /path/to/dhcp-ip-relocation      # installs the neutron-migrate command
~/neutron-migrate-venv/bin/neutron-migrate --help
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
neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --network vlan100-net --dry-run

# apply, 10 s pause between ports
neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --network vlan100-net --pause 10 -y

# all networks of a project, keep the top 5 addresses for HSRP/VIPs outside Neutron
neutron-migrate dhcp-move --project proj-a --exclude 10.100.0.250-10.100.0.254 -y

# with a data-plane check after each port
neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --network vlan100-net -y \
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

```bash
neutron-migrate net-sync --src-rc /etc/kolla/admin-openrc.sh --dst-rc /root/dst-openrc.sh \
  --network vlan100-net --dry-run
neutron-migrate net-sync --src-rc /etc/kolla/admin-openrc.sh --dst-rc /root/dst-openrc.sh \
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
  are reported, never changed). Same VLAN with other CIDRs, or a source CIDR on another dest VLAN -> ERROR.
* Dest project = same name (same domain name when the source domain is not `Default`), or from
  `--project-map`:

```yaml
# map.yaml: source project (name or ID): dest project (name or ID)
proj-a: proj-a-dst
5c0f7b2f6e1d4c4f9e5c3a1b2d3e4f50: ops
```

| Option | Default | |
|---|---|---|
| `--dry-run` / `-y` | required (one) | |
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

Because the dest pool is a single address already used by the metadata port, dest IPAM has nothing left to
hand out: a VM or port created on the dest network **must** get an explicit fixed IP
(`openstack server create --nic net-id=<net>,v4-fixed-ip=<ip>` or a pre-created port), otherwise Neutron
answers `No more IP addresses available` / Nova `NoMoreFixedIps`. The OVN metadata port is a `localport`:
it never answers ARP on the wire, so check it with `ip netns exec ovnmeta-<net> ip -br addr` on a dest
compute, not with `arping` from a source VM.

**DNS after migration.** If a source subnet has no `dns_nameservers`, source VMs use the DHCP port IPs as DNS
(dnsmasq), but dest OVN hands out its own default: ml2 `[ovn] dns_servers`, or else the neutron-server host's
`resolv.conf` (seen on the lab: `dns_server={127.0.0.53}`, i.e. no working DNS for VMs). net-sync warns per
such subnet (also in `--dry-run`). Set `dns_nameservers` on the source subnet before syncing, or configure
`[ovn] dns_servers` on the dest.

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
neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --rollback ./journals/dhcp-move-<tx>.json --dry-run
neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --rollback ./journals/dhcp-move-<tx>.json -y
neutron-migrate net-sync --dst-rc /root/dst-openrc.sh --rollback ./journals/net-sync-<tx>.json -y
```

  dhcp-move rollback puts the old addresses back and cycles each agent again (the preview shows the live
  current IP; it refuses if an old address is now used by another port). An entry whose apply PUT never
  reached Neutron is marked restored without an agent cycle. net-sync rollback deletes only
  networks/subnets carrying its `netsync:src=` tag, subnets first; it is refused (exit 3, journal unchanged)
  while a network has ports other than `network:distributed`/`network:dhcp`, and becomes
  `rollback_incomplete` (exit 5) only after a partial delete. Pre-existing (matched) networks are skipped.
  When resuming net-sync, an untagged dest network created by the interrupted run is adopted if its name
  matches, it has no subnets and it was created at most 120 s before the journal; otherwise the error says
  to tag it (`openstack network set --tag netsync:src=<source id> <net>`) or delete it.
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
