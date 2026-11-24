#!/usr/bin/env python3
"""Lab harness (L1b / R14): run a command on a real pty and answer its password prompt with
raw bytes: EOF (^D), an empty line, Ctrl-C (^C) or text.  Prints the child's output and rc.

usage: pty-answer.py eof|empty|intr|text:<pw> -- command args...
"""
import os
import pty
import select
import sys
import time

mode = sys.argv[1]
cmd = sys.argv[sys.argv.index("--") + 1:]
answer = {"eof": b"\x04", "empty": b"\n", "intr": b"\x03"}.get(mode) or (mode.split(":", 1)[1] + "\n").encode()

pid, fd = pty.fork()
if pid == 0:
    os.execvp(cmd[0], cmd)
buf = b""
sent = False
t0 = time.time()
while True:
    r, _, _ = select.select([fd], [], [], 1.0)
    if r:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        buf += data
        sys.stdout.write(data.decode(errors="replace"))
        sys.stdout.flush()
    if not sent and b"OS_PASSWORD for" in buf:
        time.sleep(0.3)
        os.write(fd, answer)
        sent = True
        print(f"\nHARNESS: sent {mode!r} to the pty", flush=True)
    if time.time() - t0 > 60:
        print("HARNESS: timeout", flush=True)
        os.kill(pid, 9)
        break
_, status = os.waitpid(pid, 0)
rc = os.waitstatus_to_exitcode(status)
print(f"HARNESS: child rc={rc}", flush=True)
sys.exit(rc if rc >= 0 else 128 - rc)
