#!/bin/bash
# Watch the data plane of one DHCP agent on this node for network $1 (every 0.5 s):
# qdhcp netns IPv4 addresses + dnsmasq child container + dnsmasq DNS listen sockets.
# Prints a timestamped line only when the state changes.  Ctrl-C to stop.
NET=$1
prev=""
while true; do
  ns=$(ip netns exec qdhcp-$NET ip -4 -br a 2>/dev/null | awk '$1!="lo"{$2=""; print}' | tr '\n' ' ')
  c=$(docker ps --format '{{.Names}}' 2>/dev/null | grep -c "dnsmasq_qdhcp-$NET")
  l=$(ip netns exec qdhcp-$NET ss -lunp 2>/dev/null | awk '/dnsmasq/ && /:53 /{print $4}' | grep -v -E '^127|^169|^\[' | tr '\n' ' ')
  cur="ns=[${ns:-NONE}] dnsmasq_ctr=$c listen53=[${l:-NONE}]"
  if [ "$cur" != "$prev" ]; then
    echo "$(date +%T.%N | cut -c1-12) $(hostname) $cur"
    prev="$cur"
  fi
  sleep 0.5
done
