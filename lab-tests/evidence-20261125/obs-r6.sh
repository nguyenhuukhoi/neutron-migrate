#!/bin/bash
# node-side: obs-r6.sh start|stop|show NET  (separate file so pkill never matches the caller)
NET=$2
mkdir -p /root/nm-lab
case "$1" in
start) pkill -f "[d]hcp-watch.sh"; sleep 0.3
       nohup bash /root/dhcp-watch.sh $NET > /root/nm-lab/R6-watch-$(hostname).log 2>&1 < /dev/null &
       sleep 1; echo "watch started on $(hostname)";;
stop)  pkill -f "[d]hcp-watch.sh"; echo "watch stopped on $(hostname)";;
show)  echo "== $(hostname)"
       ip netns exec qdhcp-$NET ip -br -4 a | grep -v '^lo'
       echo "dnsmasq container: $(docker ps --format '{{.Names}}' | grep dnsmasq_qdhcp-$NET)"
       echo "dnsmasq listen: $(ip netns exec qdhcp-$NET ss -lunp | awk '/dnsmasq/{print $4}' | sort -u | tr '\n' ' ')"
       grep -h classless /var/lib/docker/volumes/neutron_metadata_socket/_data/../../../neutron_metadata_socket 2>/dev/null
       docker exec neutron_dhcp_agent cat /var/lib/neutron/dhcp/$NET/opts 2>/dev/null | grep -E "classless|dns-server";;
esac
