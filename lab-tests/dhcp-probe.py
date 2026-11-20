#!/usr/bin/env python3
"""DHCP DISCOVER probe for lab measurement (run inside a qdhcp-<net> netns).

Sends a DISCOVER every INTERVAL seconds with chaddr = MAC of a known VM port and
logs which DHCP servers (option 54 / source IP) answered within the wait window.
Used to measure the per-agent DHCP gap while neutron-migrate dhcp-move cycles an
agent.  Replies are captured with an AF_PACKET/ETH_P_ALL socket because the kernel
drops a UDP reply whose source address (169.254.169.254 of the other agent) is
also local to this netns before it reaches a UDP socket, and because only ETH_P_ALL
sockets see the frames the local dnsmasq sends out.

usage: dhcp-probe.py IFACE VM_MAC [interval=1.0] [wait=0.8]
"""
import random
import socket
import struct
import subprocess
import sys
import time

ETH_P_ALL = 0x0003
ETHERTYPE_IPV4 = bytes.fromhex("0800")

iface = sys.argv[1]
mac = bytes.fromhex(sys.argv[2].replace(":", ""))
interval = float(sys.argv[3]) if len(sys.argv) > 3 else 1.0
wait = float(sys.argv[4]) if len(sys.argv) > 4 else 0.8

# source address: the subnet address of the tap, never 169.254.169.254 (the other
# agent's kernel would drop a DISCOVER whose source is one of its own addresses)
src = ""
for line in subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", iface],
                           capture_output=True, text=True).stdout.splitlines():
    cand = line.split()[3].split("/")[0]
    if not cand.startswith("169.254."):
        src = cand
        break

s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
s.setsockopt(socket.SOL_SOCKET, 25, iface.encode())  # SO_BINDTODEVICE
s.bind((src, 68))
r = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
r.bind((iface, 0))
r.settimeout(0.1)

MAGIC = bytes.fromhex("63825363")


def discover(xid):
    pkt = struct.pack("!BBBBIHH4s4s4s4s16s", 1, 1, 6, 0, xid, 0, 0x8000,
                      bytes(4), bytes(4), bytes(4), bytes(4), mac + bytes(10))
    pkt += bytes(192) + MAGIC
    pkt += bytes.fromhex("350101")      # DHCPDISCOVER
    pkt += bytes.fromhex("37020136")    # param request: subnet, server id
    pkt += bytes.fromhex("ff")
    return pkt


def parse(frame):
    if len(frame) < 42 or frame[12:14] != ETHERTYPE_IPV4 or frame[23] != 17:
        return None
    ihl = (frame[14] & 0x0F) * 4
    src_ip = socket.inet_ntoa(frame[26:30])
    udp = frame[14 + ihl:]
    if struct.unpack("!H", udp[2:4])[0] != 68:
        return None
    data = udp[8:]
    if len(data) < 240 or data[236:240] != MAGIC:
        return None
    xid = struct.unpack("!I", data[4:8])[0]
    yiaddr = socket.inet_ntoa(data[16:20])
    i, opts = 240, {}
    while i < len(data):
        t = data[i]
        if t == 255:
            break
        if t == 0:
            i += 1
            continue
        ln = data[i + 1]
        opts[t] = data[i + 2:i + 2 + ln]
        i += 2 + ln
    sid = socket.inet_ntoa(opts[54]) if 54 in opts else "?"
    return xid, yiaddr, f"sid={sid}/src={src_ip}"


print(f"# probe start iface={iface} src={src} mac={sys.argv[2]} interval={interval}s wait={wait}s", flush=True)
while True:
    xid = random.randint(1, 0xFFFFFFFF)
    t0 = time.time()
    try:
        s.sendto(discover(xid), ("255.255.255.255", 67))
    except OSError as exc:
        print(f"{time.strftime('%H:%M:%S')} SEND-ERROR {exc} (netns gone? exiting so the wrapper loop re-attaches)", flush=True)
        sys.exit(1)
    servers = {}
    while time.time() - t0 < wait:
        try:
            data, _ = r.recvfrom(4096)
        except socket.timeout:
            continue
        res = parse(data)
        if res and res[0] == xid:
            servers.setdefault(res[2], round(time.time() - t0, 3))
    ts = time.strftime("%H:%M:%S", time.localtime(t0)) + f".{int((t0 % 1) * 1000):03d}"
    if servers:
        print(f"{ts} OFFER " + " ".join(f"{k}({v}s)" for k, v in sorted(servers.items())), flush=True)
    else:
        print(f"{ts} NO-OFFER", flush=True)
    time.sleep(max(0.0, interval - (time.time() - t0)))
