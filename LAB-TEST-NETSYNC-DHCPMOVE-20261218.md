# Lab test: net-sync includes dhcp-move (2026-12-18)

Design: [DESIGN-NETSYNC-DHCPMOVE.md](DESIGN-NETSYNC-DHCPMOVE.md). Script:
[lab-tests/netsync-dhcpmove.sh](lab-tests/netsync-dhcpmove.sh). Evidence:
[lab-tests/evidence-20261218/](lab-tests/evidence-20261218/) (`round1/` on `d321a28`, `round2/` on `fd6d0bf`).

## Setup

Source lab-ovsdhcp-1/2 (ML2/OVS, **2 DHCP agents**), dest lab-ovnsync-1 (OVN). Tool run from the source
node with `/opt/neutron-migrate-venv` (openstacksdk 4.24.0).

| Network | Source | Dest before the run |
|---|---|---|
| `nmdm-20261218-v109` VLAN 109, `10.109.0.0/24` | DHCP ports `.2` (agent 2), `.3` (agent 1) | - |
| `nmdm-20261218-v108` VLAN 108, `10.108.0.0/24` | DHCP ports `.2`, `.3` | exists, pool `[.8]`, metadata `.8` |
| `dhcp-test-net` | vxlan | - |

Every run selects the three networks:
`net-sync --src-rc <src> --dst-rc <dst> --network nmdm-20261218-v109 --network nmdm-20261218-v108 --network dhcp-test-net --pause 15`.

## Results

| # | Step | Round 1 (`d321a28`) | Round 2 (`fd6d0bf`) |
|---|---|---|---|
| A | `--dry-run` | exit 0. `DHCP-MOVE PLAN`: v109 `.3 -> .254`, `.2 -> .253`. `PLAN`: v109 create, metadata `[10.109.0.4]`; v108 `skip (match)` + INFO `exists on dest: metadata 10.108.0.8, pool [10.108.0.8]; skipped`; vxlan `skip (not vlan)` + WARN | same |
| B (L3) | `-y`, Ctrl-C during the pause after the first port | exit 4. `P1 10.109.0.3 -> 10.109.0.254`, `P4 ACTIVE after 4.5s (DHCP gap on lab-ovsdhcp-1: 6.8s API-observed)`, then `interrupted (Ctrl-C) during --pause`. Dest: nothing created | same |
| C | same `-y` command again | exit 0. `RESUMING journal`, port 1 `already applied`, port 2 `.2 -> .253`, `DHCP-MOVE done: 2 ports`, v108 `SKIP (match)`, v109 `N2 ... pool [10.109.0.4] metadata 10.109.0.4 OK` | same |
| | resume plan | **BUG**: `DHCP-MOVE PLAN` also listed the 2 ports of v108 (`3 ports to change`). The engine only ran the child journal, so v108 was not touched | fixed: v109 only, `1 ports to change` |
| D | same `-y` again | exit 0, `0 ports to change`, `Nothing to create` | same |
| E | `--rollback <journal> --dry-run` | exit 0 | exit 0 |
| F (L4) | `--rollback <journal> -y` | exit 0. Dest first: `R2 deleted subnet`, `R3 deleted network` (v108 `SKIP (pre-existing)`), then `source DHCP relocation: rolling back`: `.253 -> .2`, `.254 -> .3` | same |

Source state after each step (both rounds):

| After | v109 DHCP | v108 DHCP | Dest v109 | Dest v108 |
|---|---|---|---|---|
| setup | `.2 .3` | `.2 .3` | - | metadata `.8` |
| B (interrupted) | `.2 .254` | `.2 .3` | - | metadata `.8` |
| C (resumed) | `.253 .254` | `.2 .3` | metadata `.4` | metadata `.8` |
| F (rollback) | `.2 .3` | `.2 .3` | - | metadata `.8` |

v108 (skipped, D2) was never relocated. Lab networks deleted on both clouds after round 2.

## Bug found and fixed

On resume, `match()` returns `resume` for a network the journal recorded as `skip`, because its dest id
is in the journal. The DHCP step then planned that network again. In this lab it only showed up in the
table: the child journal already existed and the engine runs only the child's ports. But after a crash
**before** the child journal was written, the rebuilt plan would relocate a skipped network.

Fix `fd6d0bf`: relocate only when this run creates the network (the journal entry is not `skip`).
Unit test `test_resume_does_not_relocate_a_skipped_network` fails without the fix and passes with it.

Unit tests: `226 passed`.

## Not covered here

* 3 DHCP agents: unit tests only (the lab has 2 agents).
* A VM renewing DHCP during the run: measured earlier (0 s gap with 2 agents, 6-9 s with 1); the
  relocation engine is unchanged.
* `--auto-quota` on a real cloud.
