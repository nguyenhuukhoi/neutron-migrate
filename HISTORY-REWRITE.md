# History rewrite 2026-11-25

Before the first public push, every commit was rewritten to replace internal lab IPv4 addresses with RFC 5737 documentation ranges (`203.0.113.0/24`, `198.51.100.0/24`) and to build the fake test password in `tests/test_rc.py` at run time. Content and behaviour are otherwise unchanged.

Reports in this repo (`LAB-TEST-*.md`, `UNIT-TEST-REPORT.md`, designs) cite the **old** commit IDs. Use this table to translate them.

| Old | New | Subject |
|---|---|---|
| `6e54351` | `6e54351` | Import change_dhcp_ip.py as reviewed (baseline) + review report |
| `d46ac67` | `d46ac67` | REVIEW.md: point to baseline commit |
| `d68c1a0` | `ec23961` | Design: dhcp-move (v2, IPv4) and net-sync (source -> dest OVN) |
| `5c2ea4e` | `e52cbb6` | Design final: copy mtu, one-IP dest pool, drop v1 compatibility; remove old script |
| `96285b4` | `9a0be34` | neutron-migrate: package skeleton and shared modules |
| `6d0dabe` | `590f059` | dhcp-move: move DHCP-agent port IPv4 to the subnet top and re-plumb agents |
| `94c9629` | `5f6ff1d` | net-sync: create source provider networks/IPv4 subnets on the dest OVN cloud |
| `14eb056` | `14690f6` | Docs: README for neutron-migrate and unit test report |
| `f9c38ad` | `8369d51` | AAP covering a whole subnet is a preflight ERROR (review 1B) |
| `a22caa6` | `56a6b71` | Resume a journal covered by the selection; remove --no-resume (review 2A, F4, F8) |
| `243067c` | `8c60b9f` | dhcp-move: review fixes F2, F6, F7, F9, F10, F12, F13 |
| `0930b01` | `5d554fb` | net-sync: review fixes F3, F5, F11 |
| `4c4599f` | `56a22eb` | Shared fixes: rc stderr, journal key validation, read retries (review F14-F16) |
| `b04dd06` | `5611bd6` | net-sync: accept 'OVN Controller Gateway agent' as an OVN chassis (lab bug) |
| `ad01237` | `eda3b32` | Cleanups from the code review |
| `36dd2cd` | `117fff0` | tests/fake_cloud: set created_at in the Network constructor |
| `bed1eba` | `c31bc50` | Docs: record review changes in designs, README and test report |
| `465cc4c` | `ba50c5f` | lab-tests: helpers and evidence for the 2026-11-20 lab run (bed1eba) |
| `d734ca9` | `0e810b6` | Lab test report: dhcp-move on the kolla 2026.1 ML2/OVS lab (L0-L17) |
| `b5ed8ea` | `032da5e` | Lab test report: net-sync OVS -> OVN on the 2026.1 labs (N0-N15) |
| `a3b694b` | `d89b977` | net-sync: never send tags in POST, always set_tags after create (lab BUG-NS1) |
| `53f8c42` | `f4b23fc` | Any 403 before apply is a preflight ERROR, not a traceback (lab BUG-DM1) |
| `3197464` | `9034a9a` | rc: password prompt at EOF is exit 2, not an EOFError traceback (lab BUG-DM3) |
| `7475c25` | `6e064a1` | Messages: class name once in errors; no fake DHCP gap on resume (lab COSM-1, COSM-2) |
| `a79da60` | `2e5e3b7` | net-sync: dest rejecting the first create is exit 3 with nothing to clean (lab OBS-NS3) |
| `2f23b40` | `374720d` | Docs: lab-test fixes in README, designs and unit test report |
| `98719cc` | `0573f62` | Lab test report: dhcp-move rerun on 2f23b40 (L1b, L17, L9 regression, R15) |
| `13499e6` | `83dd405` | Lab test report: net-sync rerun on 2f23b40 (N4-N6, crash before tags, N13, member creds) |
| `c1b3601` | `c4d7502` | lab-tests: evidence for the 2026-11-25 rerun (2f23b40) |
| `19ba2b4` | `9b25af7` | Empty (policy-filtered) agent list means non-admin credentials (lab OBS-DM-6, OBS-NS6) |
| `3b5b1da` | `94fcc87` | net-sync: hidden provider attributes mean non-admin source creds (lab OBS-NS5) |
| `bfda96a` | `1686bcb` | net-sync: WARN when a source subnet has no dns_nameservers (lab OBS-NS7) |
| `506ff28` | `15ab98a` | Docs: lab rerun fixes (non-admin detection, DNS warning) |
