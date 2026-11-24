#!/bin/bash
# R6 regression: dhcp-move rollback + apply cycle on vlan102-net with data-plane checks on both nodes
. /root/nm-env2.sh; cd /root/nm-lab
N2=b2b0923f-87d7-4e54-b4d8-2cac706feab2
J1=journals/dhcp-move-c5884ffd-a901-427c-ab94-b1b781767291.json
scp -q /root/obs-r6.sh 203.0.113.213:/root/
for h in 203.0.113.211 203.0.113.213; do ssh $h bash /root/obs-r6.sh start $N2; done
echo "### R6a rollback $J1 (.254/.253 -> .2/.3)"
$NM dhcp-move --src-rc $SRC --rollback $J1 -y 2>&1 | grep -vE "^  on lab-|manual data-plane"; echo "exit=${PIPESTATUS[0]}"
for h in 203.0.113.211 203.0.113.213; do ssh $h bash /root/obs-r6.sh show $N2; done
$O port list --network vlan102-net --device-owner network:dhcp --long -c ID -c "Fixed IP Addresses" -c Status -f value
echo "### R6b apply -y (.2/.3 -> .254/.253)"
$NM dhcp-move --src-rc $SRC --network vlan102-net -y 2>&1 | grep -vE "^  on lab-|manual data-plane"; echo "exit=${PIPESTATUS[0]}"
for h in 203.0.113.211 203.0.113.213; do ssh $h bash /root/obs-r6.sh show $N2; done
$O port list --network vlan102-net --device-owner network:dhcp --long -c ID -c "Fixed IP Addresses" -c Status -f value
sleep 3
for h in 203.0.113.211 203.0.113.213; do ssh $h bash /root/obs-r6.sh stop $N2; done
scp -q 203.0.113.213:/root/nm-lab/R6-watch-*.log /root/nm-lab/
echo "### watch logs"; cat /root/nm-lab/R6-watch-lab-ovsdhcp-1.log /root/nm-lab/R6-watch-lab-ovsdhcp-2.log
J2=$(ls -t journals/dhcp-move-*.json | head -1); echo "apply journal=$J2"
python3 - "$J1" "$J2" <<'PY'
import json, sys
j1 = json.load(open(sys.argv[1])); j2 = json.load(open(sys.argv[2]))
print("rollback journal status:", j1["status"], [(p["port_id"][:8], p["rollback"]["step"], p["rollback"].get("gap_seconds")) for p in j1["ports"]])
print("apply journal status:", j2["status"], [(p["port_id"][:8], p["apply"]["step"], p["apply"].get("gap_seconds")) for p in j2["ports"]])
PY
