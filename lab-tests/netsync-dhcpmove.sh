#!/bin/bash
# Lab check for "net-sync includes dhcp-move" (DESIGN-NETSYNC-DHCPMOVE, 2026-12-18).
# Runs on lab-ovsdhcp-1 (source, 2 DHCP agents). Dest: lab-ovnsync-1.
#   setup     source VLAN 109 (DHCP ports low), VLAN 108 on both clouds (dest metadata .8)
#   l1l2      dry-run, then apply interrupted during the relocation (L3), rerun = resume, rerun = no-op
#   rollback  dest first, then DHCP ports back (L4)
#   teardown  delete everything this script created
set -u
[ "$(hostname)" = lab-ovsdhcp-1 ] || { echo "wrong host"; exit 1; }
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
W=/root/nmdm-20261218
PY=/opt/neutron-migrate-venv/bin/python
SRC_RC=/opt/ovsdhcp/admin-openrc.sh
DST_RC=/root/dst-openrc.sh
OS=/opt/ovsdhcp/osc-venv/bin/openstack
N9=nmdm-20261218-v109
N8=nmdm-20261218-v108
VX=dhcp-test-net        # existing vxlan network on the source lab
J=$W/journals
mkdir -p "$J"
SEL=(--network $N9 --network $N8 --network $VX)

nm() {  # nm <label> <timeout-or-0> args...
  local label=$1 t=$2; shift 2
  echo "\$ neutron-migrate net-sync $*" >"$W/$label.log"
  if [ "$t" = 0 ]; then
    (cd "$W/code" && $PY -m neutron_migrate net-sync --src-rc $SRC_RC --dst-rc $DST_RC --journal-dir "$J" "$@") \
      >>"$W/$label.log" 2>&1
  else  # L3: Ctrl-C once the first port is done (the "pause" line), at most $t s of waiting
    (cd "$W/code" && exec $PY -m neutron_migrate net-sync --src-rc $SRC_RC --dst-rc $DST_RC \
      --journal-dir "$J" "$@") >>"$W/$label.log" 2>&1 &
    local pid=$! i=0
    until grep -q "^  pause " "$W/$label.log" || [ $i -ge $((t * 10)) ] || ! kill -0 $pid 2>/dev/null; do
      sleep 0.1; i=$((i + 1))
    done
    kill -INT $pid 2>/dev/null
    wait $pid
  fi
  local rc=$?
  echo "exit=$rc" >>"$W/$label.log"
  echo "== $label exit=$rc"
}

state() {
  {
    echo "# source DHCP ports"
    ( source $SRC_RC
      for n in $N9 $N8; do echo "$n: $($OS port list --network $n --device-owner network:dhcp -f value \
        -c 'Fixed IP Addresses' | grep -o "ip_address': '[0-9.]*" | cut -d"'" -f3 | sort -t. -k4 -n | tr '\n' ' ')"; done )
    echo "# dest"
    ( source $DST_RC
      for n in $N9 $N8; do
        id=$($OS network list --name $n -f value -c ID)
        [ -z "$id" ] && { echo "$n: (none)"; continue; }
        pools=$($OS subnet list --network $id -f value -c 'Allocation Pools' 2>/dev/null | tr '\n' ' ')
        meta=$($OS port list --network $id --device-owner network:distributed -f value -c 'Fixed IP Addresses' \
          | grep -o "ip_address': '[0-9.]*" | cut -d"'" -f3 | tr '\n' ' ')
        echo "$n: id=$id pools=$pools metadata=$meta"
      done )
  } >"$W/$1.log" 2>&1
  echo "== state -> $1.log"; cat "$W/$1.log"
}

case "${1:-}" in
setup)
  ( source $SRC_RC
    for v in 109 108; do
      n=nmdm-20261218-v$v
      $OS network create $n --provider-network-type vlan --provider-physical-network physnet1 \
        --provider-segment $v --mtu 1400 -f value -c id
      $OS subnet create $n-v4 --network $n --subnet-range 10.$v.0.0/24 --dhcp \
        --allocation-pool start=10.$v.0.2,end=10.$v.0.200 --dns-nameserver 192.0.2.53 -f value -c id
    done )
  ( source $DST_RC
    $OS network create $N8 --provider-network-type vlan --provider-physical-network physnet1 \
      --provider-segment 108 --mtu 1400 -f value -c id
    $OS subnet create $N8-v4 --network $N8 --subnet-range 10.108.0.0/24 --dhcp \
      --allocation-pool start=10.108.0.8,end=10.108.0.8 -f value -c id )
  sleep 20   # let both DHCP agents create their ports
  state s0-initial
  ;;
run)
  nm a-dry-run 0 "${SEL[@]}" --pause 15 --dry-run
  nm b-apply-interrupted 180 "${SEL[@]}" --pause 15 -y     # L3: Ctrl-C during the pause before port 2
  state s1-after-interrupt
  nm c-rerun-resume 0 "${SEL[@]}" --pause 15 -y
  state s2-after-resume
  nm d-rerun-noop 0 "${SEL[@]}" --pause 15 -y
  ;;
rollback)
  nm e-rollback-dry 0 --rollback "$(ls $J/net-sync-*.json | head -1)" --dry-run
  nm f-rollback 0 --rollback "$(ls $J/net-sync-*.json | head -1)" --pause 15 -y
  state s3-after-rollback
  ;;
teardown)
  ( source $SRC_RC; for n in $N9 $N8; do $OS subnet delete $n-v4; $OS network delete $n; done )
  ( source $DST_RC; $OS subnet delete $N8-v4 2>/dev/null; $OS network delete $N8 2>/dev/null
    id=$($OS network list --name $N9 -f value -c ID); [ -n "$id" ] && echo "LEFTOVER dest $N9 $id" )
  echo "teardown done"
  ;;
*) echo "usage: $0 setup|run|rollback|teardown"; exit 2;;
esac
