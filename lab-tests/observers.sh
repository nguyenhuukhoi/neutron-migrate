#!/bin/bash
# Start/stop the data-plane observers used by the dhcp-move lab tests.
# Runs on lab-ovsdhcp-1 (needs /root/nm-env.sh, /root/dhcp-probe.py, /root/dhcp-watch.sh on both nodes).
#   observers.sh start <tag>   - on both nodes: dhcp-watch.sh + dhcp-probe.py (restarted when the netns
#                                disappears) writing /root/nm-lab/<tag>-{watch,probe}-<node>.log;
#                                in VM l2test-src: a dhcpcd -T loop writing /tmp/dhcp-loop.log
#   observers.sh stop <tag>    - stop everything and collect the logs into /root/nm-lab/<tag>-*
. /root/nm-env.sh
TAG=$2
VM_MAC=fa:16:3e:13:b9:0d   # l2test-src port 37f9aa7d-4b91-49f5-820f-29a4fb06e7e4
VM_IP=10.100.0.50
NODES="203.0.113.211 203.0.113.213"
mkdir -p /root/nm-lab

write_node_script() {
  # node-side start/stop; a separate file so that pkill -f never matches the shell running it
  cat > /root/obs-node.sh <<EOF
#!/bin/bash
# usage: obs-node.sh start|stop TAG
mkdir -p /root/nm-lab
pkill -f "[d]hcp-watch.sh"; pkill -f "[p]robe-loop.sh"; pkill -f "[d]hcp-probe.py"
if [ "\$1" = start ]; then
  sleep 0.3
  nohup bash /root/dhcp-watch.sh $NET > /root/nm-lab/\$2-watch-\$(hostname).log 2>&1 < /dev/null &
  nohup bash /root/probe-loop.sh > /root/nm-lab/\$2-probe-\$(hostname).log 2>&1 < /dev/null &
  sleep 1
fi
echo "\$1 done on \$(hostname): \$(pgrep -fc '[d]hcp-watch.sh|[p]robe-loop.sh') observer processes"
EOF
  cat > /root/probe-loop.sh <<EOF
#!/bin/bash
while true; do
  IF=\$(ip netns exec qdhcp-$NET ip -o link 2>/dev/null | awk -F': ' '/tap/{print \$2}' | cut -d@ -f1 | head -1)
  if [ -n "\$IF" ]; then
    ip netns exec qdhcp-$NET python3 /root/dhcp-probe.py \$IF $VM_MAC 1 0.8 2>&1
  fi
  echo "\$(date +%T.%N | cut -c1-12) PROBE-RESTART (netns or tap missing)"
  sleep 0.5
done
EOF
  chmod +x /root/obs-node.sh /root/probe-loop.sh
  scp -q /root/obs-node.sh /root/probe-loop.sh 203.0.113.213:/root/
}

# cirros (busybox): no pkill, no sftp-server
VM_LOOP='#!/bin/sh
while true; do
  T=$(date +%T)
  R=$(sudo dhcpcd -T -t 4 eth0 2>&1 | grep -oE "new_dhcp_server_identifier=.*|new_classless_static_routes=.*|timed out|timeout" | tr "\n" " ")
  echo "$T ${R:-NO-ANSWER}"
  sleep 1
done'
# DHCPCD_T=1 LOOP_SLEEP=0.3 for a finer gap measurement (single-agent test L12)
VM_LOOP=${VM_LOOP//-t 4 eth0/-t ${DHCPCD_T:-4} eth0}
VM_LOOP=${VM_LOOP//  sleep 1/  sleep ${LOOP_SLEEP:-1}}

vm_ssh() { ip netns exec qdhcp-$NET ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=no -i /root/.ssh/l2test cirros@$VM_IP "$@"; }

VM_START='ps | grep "[d]hcp-loop.sh\|[d]hcpcd -T" | while read pid rest; do sudo kill $pid 2>/dev/null; done
sleep 1; rm -f /tmp/dhcp-loop.log; chmod +x /tmp/dhcp-loop.sh
nohup /tmp/dhcp-loop.sh > /tmp/dhcp-loop.log 2>&1 < /dev/null &
sleep 3; echo started in VM; tail -n 1 /tmp/dhcp-loop.log'
VM_STOP='ps | grep "[d]hcp-loop.sh\|[d]hcpcd -T" | while read pid rest; do sudo kill $pid 2>/dev/null; done
cat /tmp/dhcp-loop.log'

vm_ssh() { ip netns exec qdhcp-$NET ssh -o ConnectTimeout=10 -o StrictHostKeyChecking=no -i /root/.ssh/l2test cirros@$VM_IP "$@"; }
vm_put() { printf '%s\n' "$2" | vm_ssh "cat > $1"; }   # cirros has no sftp-server, so no scp

case "$1" in
start)
  write_node_script
  for h in $NODES; do ssh $h bash /root/obs-node.sh start $TAG; done
  vm_put /tmp/dhcp-loop.sh "$VM_LOOP"
  vm_put /tmp/obs-start.sh "$VM_START"
  vm_ssh "sh /tmp/obs-start.sh"
  ;;
stop)
  for h in $NODES; do ssh $h bash /root/obs-node.sh stop $TAG; done
  scp -q 203.0.113.213:/root/nm-lab/$TAG-*.log /root/nm-lab/
  vm_put /tmp/obs-stop.sh "$VM_STOP"
  vm_ssh "sh /tmp/obs-stop.sh" > /root/nm-lab/$TAG-vm-dhcp-loop.log
  ls -la /root/nm-lab/$TAG-*
  ;;
*) echo "usage: $0 start|stop <tag>"; exit 2;;
esac
