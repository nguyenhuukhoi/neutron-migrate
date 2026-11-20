#!/usr/bin/env python3
"""Run a command, echo its stdout, and SIGKILL (or SIGINT with --int) it the moment a line
matching PATTERN appears.  Simulates a crash at a precise step of neutron-migrate.

usage: kill-on.py [--int] PATTERN -- command args...
prints "KILLED <signal> at <timestamp> after line: <line>" and exits with the command's rc.
"""
import os
import re
import signal
import subprocess
import sys
import time

args = sys.argv[1:]
sig = signal.SIGKILL
if args and args[0] == "--int":
    sig = signal.SIGINT
    args = args[1:]
pattern = re.compile(args[0])
cmd = args[args.index("--") + 1:]

p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
killed = False
for line in p.stdout:
    sys.stdout.write(line)
    sys.stdout.flush()
    if not killed and pattern.search(line):
        os.kill(p.pid, sig)
        killed = True
        print(f"KILLED {sig.name} at {time.strftime('%H:%M:%S')}.{int(time.time() * 1000) % 1000:03d} "
              f"after line: {line.rstrip()}", flush=True)
rc = p.wait()
print(f"command rc={rc}", flush=True)
sys.exit(rc)
