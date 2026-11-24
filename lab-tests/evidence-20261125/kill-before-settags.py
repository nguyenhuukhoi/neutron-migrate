#!/usr/bin/env python3
"""Lab harness: simulate a crash of neutron-migrate net-sync between the dest create and the
tags PUT (R8).  The tool prints nothing between the two calls, so kill-on.py cannot be used;
this wrapper patches NeutronOps.set_tags at runtime and SIGKILLs its own process the first
time set_tags() is called for KIND (network|subnet).  The tool's code is NOT modified.

usage: /opt/neutron-migrate-venv-2f23b40/bin/python /root/kill-before-settags.py KIND net-sync ...
"""
import os
import signal
import sys
import time

from neutron_migrate import neutron_ops
from neutron_migrate.cli import main

KIND = sys.argv[1]
_orig = neutron_ops.NeutronOps.set_tags


def _crash(self, kind, resource_id, tags):
    if kind == KIND:
        print(f"HARNESS: SIGKILL at {time.strftime('%H:%M:%S')} before set_tags({kind}, {resource_id}, {tags})",
              flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
    return _orig(self, kind, resource_id, tags)


neutron_ops.NeutronOps.set_tags = _crash
sys.exit(main(sys.argv[2:]))
