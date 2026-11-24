#!/bin/bash
# R15 (COSM-2): crash after P2 on vlan103-net, rerun -> gap "not measured"; then clean up everything but vlan102-net
. /root/nm-env2.sh; cd /root/nm-lab
echo "### R15a kill after P2 removed (vlan103-net)"
python3 /root/kill-on.py "P2 removed" -- $NM dhcp-move --src-rc $SRC --network vlan103-net -y 2>&1 | grep -E "journal:|P1|P2|KILLED|command rc"
J=$(ls -t journals/dhcp-move-*.json | head -1); echo "journal=$J"
python3 -c "import json,sys; j=json.load(open(sys.argv[1])); print('status:', j['status'], [(p['port_id'][:8], p['apply']['step'], p['apply'].get('removed_at'), p['apply'].get('gap_seconds')) for p in j['ports']])" $J
echo "### R15b rerun same command"
$NM dhcp-move --src-rc $SRC --network vlan103-net -y 2>&1 | grep -E "RESUMING|^\[|P1|P2|P3|P4|APPLIED|ERROR"; echo "exit=${PIPESTATUS[0]}"
python3 -c "import json,sys; j=json.load(open(sys.argv[1])); print('status:', j['status'], [(p['port_id'][:8], p['apply']['step'], 'gap', p['apply'].get('gap_seconds')) for p in j['ports']])" $J
echo "### cleanup: rollback $J"
$NM dhcp-move --src-rc $SRC --rollback $J -y 2>&1 | grep -E "ROLLED|ERROR|P4"; echo "exit=${PIPESTATUS[0]}"
echo "### cleanup: net-sync rollback vlan103-net on dest"
$NM net-sync --src-rc $SRC --dst-rc $DST --rollback journals/net-sync-a7a62f11-9d92-43ad-a912-8faa58e8bb5a.json -y 2>&1 | grep -E "R2|R3|ROLLED|ERROR"; echo "exit=${PIPESTATUS[0]}"
echo "### cleanup: source vlan103-net, vlan105-net, nm-member, rc files"
$O network delete vlan103-net vlan105-net && echo "networks deleted"
$O user delete nm-member && echo "nm-member deleted"
rm -f /root/member-openrc.sh /root/member-dst-openrc.sh /tmp/rc-prompt.sh /tmp/dst-prompt.sh; ls /tmp/*prompt* /root/member-*openrc.sh 2>/dev/null; echo "rc files gone"
$O network list -c Name -f value; $O port list --network vlan102-net --device-owner network:dhcp --long -c "Fixed IP Addresses" -c Status -f value
ls journals | wc -l; ls journals2; ls -la journals/.lock 2>/dev/null
