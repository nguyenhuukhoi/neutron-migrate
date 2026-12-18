# Design: net-sync includes dhcp-move

Status: implemented on `feature/netsync-includes-dhcp-move`. Base: `main` = `3c6e86b`.

## 1. Problem

`net-sync` chooses the dest metadata IP `X` as the first address after `network + 3` that is free in both
clouds. When the source DHCP ports still sit at low addresses, `X` is picked around them.

Example: `/24`, source DHCP ports at `.4` and `.5` → `X = .6`. A later `dhcp-move` frees `.4`. The rule
now wants `.4`, so the next `net-sync` stops with
`existing dest subnet ... rule wants .4 ... unsafe allocation pool or metadata IP`. A dest network made by
other means (metadata `.8`) is blocked the same way, and that ERROR stops every other network in the run.

## 2. Decisions (user, 2026-12-18)

| # | Decision |
|---|---|
| D1 | `net-sync` always runs the DHCP relocation step first. There is no flag. `dhcp-move` stays as a standalone subcommand, unchanged. |
| D2 | A network that already exists on dest (VLAN and CIDR match) is skipped entirely: no metadata IP or pool check, and no DHCP relocation on the source. One INFO line shows the existing dest metadata IP and pool. |
| D3 | VLAN matches but CIDR differs (or the reverse): still ERROR. |
| D4 | A source network can have 2 or 3 DHCP agents, so a subnet can have 2 or 3 DHCP ports. All of them are relocated, one port at a time. |
| D6 | Exception to D2: an existing dest metadata IP that is alive on the source (fixed IP, allowed address pair or gateway of the source subnet) is a duplicate IP on the shared VLAN: ERROR, the run stops, nothing changed (user, 2026-12-18, after lab round 3). |
| D5 | VLAN networks only. Any other type (vxlan, geneve, flat, ...) is skipped with a WARN (`skip (not vlan)`) instead of an ERROR that stops the run. |

D2 also covers the default of not relocating DHCP for skipped networks. That network's dest pool is already
one IP, so relocating gains nothing and costs a DHCP gap on single-agent networks. The user can flip this.

## 3. Flow

| Phase | Source | Dest | Notes |
|---|---|---|---|
| P0 connect | admin check | admin check | unchanged |
| P1 select + match | read | read | `create` / `skip` / `error` per network, unchanged |
| P2 DHCP plan | read | - | `dhcpmove.planner.plan_network` + `preflight.check_network`, **only for `create` networks** |
| P3 net-sync plan | read | read | `X` from the **predicted** source occupancy (§4) |
| P4 preflight gate | - | - | any ERROR from P1 to P3 → exit 3, nothing changed on either cloud |
| dry-run | - | - | print `DHCP-MOVE PLAN`, `NET-SYNC PLAN`, then issues; exit 0 |
| A0 quota | - | raise (`--auto-quota`) | before any source change, so a quota failure leaves the source untouched |
| A1 DHCP relocation | **write** | - | all `create` networks, one port at a time, `--pause` between ports |
| A2 create | read | **write** | `X` recomputed from live data (existing `_x_now`); WARN if it differs from the plan |

All relocations (A1) finish before any create (A2):

| Option | For | Against |
|---|---|---|
| **All A1, then all A2 (chosen)** | `X` is computed once the source is in its final state. Resume has 2 clear phases. A1 is useful on its own: if A2 fails, the source is in the target state anyway. | A failure in A2 leaves source changes in place. They are harmless and are the goal of step 1. |
| Per network (A1+A2, then the next network) | smaller blast radius | resume state is interleaved; `X` of later networks can change while earlier ones are created |

## 4. Predicted metadata IP

Source occupancy for `X` = all source ports, but each DHCP port planned to move contributes its **target**
IP instead of its current IP.

| Subnet `10.0.0.0/24`, 3 agents | DHCP ports now | Planned | Occupied for `X` | `X` |
|---|---|---|---|---|
| today, no prediction | `.4 .5 .6` | - | `.4 .5 .6` | `.7` |
| with prediction | `.4 .5 .6` | `.254 .253 .252` | `.252 .253 .254` | `.4` |

`WHY NOT FIRST IP` is computed from the predicted occupancy. A2 recomputes from live data and keeps the
current behaviour: WARN `metadata IP for <cidr> changed since plan: .4 -> .7`.

## 5. Multiple DHCP agents (D4)

| Case | Behaviour |
|---|---|
| 2 or 3 agents, one port each | Every port moves to the top: `.254`, `.253`, `.252`. One port at a time; the other agents keep serving, so clients see no gap (measured 0 s with 2 agents). |
| 1 agent | DHCP gap of 6 to 9 s per port (measured). The existing WARN is kept. |
| an agent is dead, admin-down or has an old heartbeat | ERROR (existing dhcp-move preflight), nothing changed |
| a port is already at its target | that port is skipped; the others move |
| stale `reserved_dhcp_port` or orphan DHCP port | ERROR (existing preflight) |

## 6. Journals and resume

One `net-sync` journal is the master. It stores the path of a child `dhcp-move` journal.

| Field (net-sync journal) | Meaning |
|---|---|
| `phase` | `dhcp_move`, then `create`, then `done` |
| `dhcp_move_journal` | path of the child journal; `null` if no port needed to move |

The child is a normal `dhcp-move` journal (same schema) plus `"owner": "<net-sync journal path>"`.

| Crash point | Rerun of the same `net-sync` command |
|---|---|
| after the master is written, before the child | the child is planned again and created |
| inside A1 | the child resumes with the existing dhcp-move engine (replan of pending ports, live check) |
| between A1 and A2 | A1 sees status `applied` and goes straight to A2 |
| inside A2 | existing net-sync resume |

A standalone `dhcp-move` that touches the same networks sees the incomplete child and stops (existing F15).
Its message names the owner: `rerun the net-sync command that owns it`.

## 7. Rollback

`net-sync --rollback <net-sync journal> -y` needs `--src-rc` when a child journal exists.

| Order | What |
|---|---|
| R-dest | delete the dest subnets and networks this journal created (existing), then restore quota |
| R-src | roll back the child journal: DHCP ports return to their old IPs (existing dhcp-move rollback) |

Dest goes first. Otherwise a DHCP port could move back onto an IP that is still the dest metadata IP
(for example `.4`).

## 8. CLI

| Option | Change |
|---|---|
| `--pause`, `--agent-timeout`, `--down-timeout`, `--heartbeat-max-age`, `--verify-cmd`, `--verify-timeout` | added to `net-sync`, same defaults as `dhcp-move` |
| `--exclude` | already shared: applies to the DHCP targets and to `X` |
| `--include-ipv6` | net-sync only. The relocation step is IPv4 only: it exists for the IPv4 metadata IP, and dest IPv6 pools are empty |
| `--src-rc` on `--rollback` | required when the journal has a child |
| journal identity keys | unchanged; the new timing options are not identity keys, so a rerun may change `--pause` |

Exit codes are unchanged: 0 ok, 2 usage, 3 preflight, 4 apply incomplete, 5 rollback incomplete.

## 9. Messages

| Before | After |
|---|---|
| WARN `source DHCP ports not relocated (run dhcp-move first)` | removed for `create` networks (they are relocated); removed for `skip` networks (D2) |
| ERROR `existing dest subnet ... rule wants ...` | removed (D2) |
| - | INFO `exists on dest: metadata 10.0.0.8, pool [10.0.0.8]; skipped`; plus WARN `existing dest pool has N addresses` when the pool is wider than one IP (still skipped, never changed) |
| ERROR `source network type vxlan not supported (only vlan/flat)` | WARN `network type vxlan: skipped (net-sync handles vlan only)` (D5) |
| - | `DHCP-MOVE PLAN` table (same columns as `dhcp-move`) before `NET-SYNC PLAN` |

## 10. Tests

Unit (fake clouds):

| # | Case |
|---|---|
| U1 | 1, 2 and 3 DHCP agents: all ports move, `X = .4` predicted and created |
| U2 | `skip` network with metadata `.8`: no ERROR, INFO line, no source port update |
| U3 | VLAN match + CIDR mismatch: ERROR, nothing changed on either cloud |
| U4 | ERROR in the DHCP plan (dead agent): nothing changed, dest untouched |
| U5 | dry-run: both tables, no write call on either cloud |
| U6 | crash at each point in §6, then rerun the same command: finishes, no duplicate |
| U7 | `X` differs at A2 (a port appeared on `.4`): WARN, next free IP used |
| U8 | rollback: dest first, then source; missing `--src-rc` with a child journal → exit 2 |
| U9 | `--auto-quota` failure: source untouched |
| U10 | standalone `dhcp-move` on a network held by an incomplete child: ERROR naming the owner |

Lab (source lab-ovsdhcp-1/2 with 2 DHCP agents, dest lab-ovnsync-1):

| # | Case |
|---|---|
| L1 | VLAN network, DHCP ports at `.2/.3`: one `net-sync` run moves them to `.254/.253` and creates dest with `X = .4` |
| L2 | network already on dest with metadata `.8`: skipped, INFO, source untouched |
| L3 | kill during A1 and during A2, rerun the same command: completes |
| L4 | rollback: dest deleted, DHCP back to `.2/.3`; VM on source keeps renewing during the whole run |

## 11. Out of scope / open questions

| # | Question |
|---|---|
| Q1 | ~~vxlan networks picked up by `--project`~~: decided D5 (vlan only, others skipped with WARN). |
| Q2 | Should rollback offer to keep the source DHCP relocation (dest only)? Default for now: rollback reverts both. |
| Q3 | `--auto-quota` (commit `3c6e86b`) has not been reviewed or lab-tested; it is tested here only as far as U9. |
