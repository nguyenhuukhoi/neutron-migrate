#!/bin/bash
# Lab check for the IPv6 "mode/RA unset" net-sync bug (2026-12-15).
# Runs on lab-ovsdhcp-1. Old code (6a23dc0) must fail with the Neutron 400, the fixed code must
# resume the same journal and finish; rerun = skip (match); rollback cleans dest.
set -u
[ "$(hostname)" = lab-ovsdhcp-1 ] || { echo "wrong host"; exit 1; }
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
W=/root/nmra-20261215
PY=/opt/neutron-migrate-venv/bin/python
SRC_RC=/opt/ovsdhcp/admin-openrc.sh
DST_RC=/root/dst-openrc.sh
OS=/opt/ovsdhcp/osc-venv/bin/openstack
NET=nmra-20261215-v110
J=$W/journals
mkdir -p "$J"

nm() {  # nm <old|fix> <label> args...
  local v=$1 label=$2; shift 2
  echo "\$ neutron-migrate net-sync $*   [code=$v]" >"$W/$label.log"
  (cd "$W/$v" && $PY -m neutron_migrate net-sync --src-rc $SRC_RC --dst-rc $DST_RC --journal-dir "$J" "$@") \
    >>"$W/$label.log" 2>&1
  local rc=$?
  echo "exit=$rc" >>"$W/$label.log"
  echo "== $label exit=$rc"
}

dst_state() {
  ( source $DST_RC
    $OS network list --name $NET -f value -c ID -c Name
    $OS subnet list --network $NET -f json -c Name -c Subnet -c "Allocation Pools" 2>/dev/null
    for s in $($OS subnet list --network $NET -f value -c ID 2>/dev/null); do
      $OS subnet show "$s" -f value -c cidr -c enable_dhcp -c ipv6_address_mode -c ipv6_ra_mode -c allocation_pools \
        | tr '\n' ' '; echo
    done
    $OS port list --network $NET --device-owner network:distributed -f value -c "Fixed IP Addresses" 2>/dev/null
  ) >"$W/$1.log" 2>&1
  echo "== dest state -> $1.log"; cat "$W/$1.log"
}

case "${1:-run}" in
setup)
  source $SRC_RC
  $OS network create $NET --provider-network-type vlan --provider-physical-network physnet1 \
    --provider-segment 110 --mtu 1400 -f value -c id
  $OS subnet create ${NET}-v6 --network $NET --ip-version 6 --subnet-range 2001:db8:110::/64 --no-dhcp \
    --allocation-pool start=2001:db8:110::1000,end=2001:db8:110::ffff -f value -c id
  $OS subnet create ${NET}-v4 --network $NET --subnet-range 10.110.0.64/26 --dhcp \
    --allocation-pool start=10.110.0.100,end=10.110.0.126 -f value -c id
  $OS subnet show ${NET}-v6 -f value -c ipv6_address_mode -c ipv6_ra_mode -c enable_dhcp
  ;;
run)
  nm old a-old-preview  --network $NET --include-ipv6 --dry-run
  nm old b-old-apply    --network $NET --include-ipv6 -y
  dst_state c-dst-after-old
  nm fix d-fix-preview  --network $NET --include-ipv6 --dry-run
  nm fix e-fix-resume   --network $NET --include-ipv6 -y
  dst_state f-dst-after-fix
  nm fix g-fix-rerun    --network $NET --include-ipv6 -y
  ;;
rollback)
  nm fix h-fix-rollback --rollback "$(ls $J/net-sync-*.json | head -1)" -y
  dst_state i-dst-after-rollback
  ;;
teardown)
  source $SRC_RC
  $OS subnet delete ${NET}-v4 ${NET}-v6 && $OS network delete $NET && echo "source cleaned"
  ;;
esac
