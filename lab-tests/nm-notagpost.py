#!/usr/bin/env python3
"""Lab harness: run neutron-migrate with the dest 'tag-creation' extension hidden.

Workaround for BUG-NS1 (see LAB-TEST-NETSYNC-20261120.md): Neutron 2026.1 (28.0.3) on the
OVN dest advertises the ``tag-creation`` extension but rejects ``tags`` in POST /networks
("Attribute 'tags' not allowed in POST"), so net-sync apply fails at network_creating.
Hiding the alias makes the tool take its ``set_tags`` path after create.  The tool's code is
NOT modified; this wrapper only patches NeutronOps.extension_aliases at runtime.

usage: /opt/neutron-migrate-venv/bin/python /root/nm-notagpost.py net-sync ...
"""
import sys

from neutron_migrate import neutron_ops
from neutron_migrate.cli import main

_orig = neutron_ops.NeutronOps.extension_aliases


def _no_tag_creation(self):
    return set(_orig(self)) - {"tag-creation"}


neutron_ops.NeutronOps.extension_aliases = _no_tag_creation
sys.exit(main())
