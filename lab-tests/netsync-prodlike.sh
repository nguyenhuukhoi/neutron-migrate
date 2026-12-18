#!/bin/bash
# Production-like lab run of net-sync with built-in DHCP relocation (2026-12-18, round 3).
# Mirrors a real dry-run: networks to create with DHCP still low, existing dest networks whose metadata IP
# differs from the rule or whose pool is wide, a vxlan network, and a dest subnet quota short by one.
# Runs on lab-ovsdhcp-1 (source, 2 DHCP agents). Dest: lab-ovnsync-1.
set -u
[ "$(hostname)" = lab-ovsdhcp-1 ] || { echo "wrong host"; exit 1; }
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
W=/root/nmpl-20261218
PY=/opt/neutron-migrate-venv/bin/python
SRC_RC=/opt/ovsdhcp/admin-openrc.sh
DST_RC=/root/dst-openrc.sh
OS=/opt/ovsdhcp/osc-venv/bin/openstack
P=nmpl-20261218
J=$W/journals
mkdir -p "$J"
SEL=(--network $P-v105 --network $P-v106 --network $P-v107 --network $P-v108 --network dhcp-test-net)

nm() {
  local label=$1; shift
  echo "\$ neutron-migrate net-sync $*" >"$W/$label.log"
  (cd "$W/code" && $PY -m neutron_migrate net-sync --src-rc $SRC_RC --dst-rc $DST_RC --journal-dir "$J" "$@") \
    >>"$W/$label.log" 2>&1
  local rc=$?
  echo "exit=$rc" >>"$W/$label.log"
  echo "== $label exit=$rc"
}

dst_project() { (source $DST_RC; $OS token issue -f value -c project_id); }
subnet_quota() { (source $DST_RC; $OS quota show --usage "$(dst_project)" -f value | awk '$1=="subnets"{print "limit="$2" used="$3}'); }

state() {
  {
    echo "# source DHCP ports"
    ( source $SRC_RC
      for v in 105 106 107 108; do echo "$P-v$v: $($OS port list --network $P-v$v --device-owner network:dhcp -f value \
        -c 'Fixed IP Addresses' | grep -o "ip_address': '[0-9.]*" | cut -d"'" -f3 | sort -t. -k4 -n | tr '\n' ' ')"; done )
    echo "# dest"
    ( source $DST_RC
      for v in 105 106 107 108; do
        id=$($OS network list --name $P-v$v -f value -c ID)
        [ -z "$id" ] && { echo "$P-v$v: (none)"; continue; }
        pools=$($OS subnet show $P-v$v-v4 -f value -c allocation_pools 2>/dev/null | tr -d '\n')
        meta=$($OS port list --network $id --device-owner network:distributed -f value -c 'Fixed IP Addresses' \
          | grep -o "ip_address': '[0-9.]*" | cut -d"'" -f3 | tr '\n' ' ')
        echo "$P-v$v: pool=$pools metadata=$meta"
      done )
    echo "# dest subnet quota: $(subnet_quota)"
  } >"$W/$1.log" 2>&1
  echo "== state -> $1.log"; cat "$W/$1.log"
}

case "${1:-}" in
setup)
  ( source $SRC_RC
    for v in 105 106 107 108; do
      $OS network create $P-v$v --provider-network-type vlan --provider-physical-network physnet1 \
        --provider-segment $v --mtu 1400 -f value -c id >/dev/null
      $OS subnet create $P-v$v-v4 --network $P-v$v --subnet-range 10.$v.0.0/24 --dhcp \
        --allocation-pool start=10.$v.0.2,end=10.$v.0.200 --dns-nameserver 192.0.2.53 -f value -c id >/dev/null
    done )
  ( source $DST_RC
    # v108: exists with metadata .8 (rule would want .4)
    $OS network create $P-v108 --provider-network-type vlan --provider-physical-network physnet1 \
      --provider-segment 108 --mtu 1400 -f value -c id >/dev/null
    $OS subnet create $P-v108-v4 --network $P-v108 --subnet-range 10.108.0.0/24 --dhcp \
      --allocation-pool start=10.108.0.8,end=10.108.0.8 -f value -c id >/dev/null
    # v107: exists with a wide pool
    $OS network create $P-v107 --provider-network-type vlan --provider-physical-network physnet1 \
      --provider-segment 107 --mtu 1400 -f value -c id >/dev/null
    $OS subnet create $P-v107-v4 --network $P-v107 --subnet-range 10.107.0.0/24 --dhcp \
      --allocation-pool start=10.107.0.2,end=10.107.0.200 -f value -c id >/dev/null
    used=$($OS quota show --usage "$(dst_project)" -f value | awk '$1=="subnets"{print $3}')
    $OS quota set --subnets $((used + 1)) "$(dst_project)" )   # 2 subnets to create, room for 1
  sleep 20
  state s0-initial
  ;;
run)
  nm a-dry-run-quota-short "${SEL[@]}" --pause 10 --dry-run
  nm b-apply-quota-short "${SEL[@]}" --pause 10 -y
  state s1-after-refused-apply
  nm c-dry-run-auto-quota "${SEL[@]}" --pause 10 --auto-quota --dry-run
  nm d-apply-auto-quota "${SEL[@]}" --pause 10 --auto-quota -y
  state s2-after-apply
  nm e-rerun "${SEL[@]}" --pause 10 --auto-quota -y
  ;;
rollback)
  nm f-rollback --rollback "$(ls $J/net-sync-*.json | head -1)" --pause 10 -y
  state s3-after-rollback
  ;;
teardown)
  ( source $SRC_RC; for v in 105 106 107 108; do $OS subnet delete $P-v$v-v4; $OS network delete $P-v$v; done )
  ( source $DST_RC
    for v in 107 108; do $OS subnet delete $P-v$v-v4; $OS network delete $P-v$v; done
    for v in 105 106; do id=$($OS network list --name $P-v$v -f value -c ID); [ -n "$id" ] && echo "LEFTOVER dest $P-v$v"; done
    $OS quota set --subnets 100 "$(dst_project)" )
  echo "teardown done; $(subnet_quota)"
  ;;
*) echo "usage: $0 setup|run|rollback|teardown"; exit 2;;
esac
