# Lab test: net-sync with an IPv6 subnet whose modes are unset (2026-12-15)

## Bug

`net-sync --include-ipv6` copied `ipv6_address_mode` and `ipv6_ra_mode` from the source subnet as is.
When the source leaves them unset (RA from a physical router, or a static IPv6 subnet with DHCP off),
the create request carried `"ipv6_ra_mode": null` and Neutron answered:

```
400 Invalid input for ipv6_ra_mode. Reason: None is not in valid_values.
```

The apply stopped at N2 (exit 4) with the dest network created and no subnet.

Direct API check on the dest (OVN, 2026.1), same network, `ipv6_address_mode=slaac`:

| Request body | Result |
|---|---|
| `"ipv6_ra_mode": null` | 400, message above |
| `ipv6_ra_mode` omitted | 201, subnet has `ipv6_ra_mode: null` |

## Fix

* `netsync/attrs.py`: IPv6 modes are sent only when set.
* `netsync/engine.py`: the create body goes through `create_subnet_body`, which drops null modes, so a
  journal written by the old code (attrs with `null`) resumes without editing.
* `tests/fake_cloud.py`: `create_subnet` rejects an explicit null mode like Neutron does. With that
  change, the old code fails 7 tests, including the existing `mode=None` case that used to pass.
* New tests: address mode set with RA unset (`slaac`, `dhcpv6-stateless`, `dhcpv6-stateful`), and resume of
  a journal that stores `"ipv6_ra_mode": null`.

Unit tests: `203 passed`.

## Lab run

Source lab-ovsdhcp-1 (ML2/OVS), dest lab-ovnsync-1 (OVN), tool from `/opt/neutron-migrate-venv`
(openstacksdk 4.24.0). Script: [lab-tests/ipv6-unset-modes.sh](lab-tests/ipv6-unset-modes.sh).
Evidence: [lab-tests/evidence-20261215/](lab-tests/evidence-20261215/).

Source network `nmra-20261215-v110`, VLAN 110, MTU 1400:

| Subnet | DHCP | Pool | IPv6 modes |
|---|---|---|---|
| `2001:db8:110::/64` | no | `::1000-::ffff` | address unset, RA unset |
| `10.110.0.64/26` | yes | `.100-.126` | - |

| # | Command | Code | Result |
|---|---|---|---|
| A | `net-sync --network nmra-20261215-v110 --include-ipv6 --dry-run` | old `6a23dc0` | exit 0, plan create |
| B | `net-sync --network nmra-20261215-v110 --include-ipv6 -y` | old | **exit 4**, `400 ... Invalid input for ipv6_ra_mode. Reason: None is not in valid_values.` |
| C | dest state after B | | network created, **no subnet** |
| D | same as A | fixed | exit 0 |
| E | same as B (rerun, no extra flag) | fixed | exit 0, `RESUMING journal ... (status apply_incomplete)`, IPv6 pool cleared after bootstrap `::4`, IPv4 pool `[10.110.0.68]`, `metadata 10.110.0.68 OK`, N3 done |
| F | dest state after E | | v6: pool `[]`, DHCP off, modes `None/None`; v4: pool `.68-.68`, metadata port `.68` |
| G | same as B | fixed | exit 0, both subnets `skip (match)` |
| H | `net-sync --rollback <journal> -y` | fixed | exit 0, 2 subnets + network deleted |
| I | dest state after H | | empty |

Source network deleted after the run.

## For a run that already failed

Install the fixed version and rerun the **same** `net-sync` command. It resumes the incomplete journal
(step E above); no manual cleanup is needed.
