# LAB TEST `net-sync` — 2026-11-20

| Mục | Giá trị |
|---|---|
| Tool | `neutron-migrate 2.0.0`, nhánh `feature/v2-agent-resync`, commit **`bed1eba`**, cài tại `/opt/neutron-migrate-venv` trên lab-ovsdhcp-1 (như LAB-TEST-DHCPMOVE-20261120.md) |
| Nguồn | kolla 2026.1 ML2/OVS, API `http://203.0.113.211:5000`, `$SRC=/opt/ovsdhcp/admin-openrc.sh` |
| Đích | kolla 2026.1 ML2/OVN all-in-one lab-ovnsync-1 `203.0.113.128`, API `http://203.0.113.128:5000`, `$DST=/root/dst-openrc.sh` (bản sao `/opt/ovnsync/admin-openrc.sh`), Neutron 28.0.3.dev60; agent `OVN Controller Gateway agent` + `OVN Metadata agent`; `physnet1` VLAN 100-110, MTU 1400; **0 network** lúc bắt đầu |
| L2 chung | VLAN 100-110 qua network `lab-sync-vlantr` của cloud chính (đã kiểm trước, GUIDE §4) |
| Chạy từ | `/root/nm-lab` trên lab-ovsdhcp-1; `. /root/nm-env.sh`; `$NM` = tool thật, `$NMW=/opt/neutron-migrate-venv/bin/python /root/nm-notagpost.py` = **harness** né BUG-NS1 (mục 3) |
| Bằng chứng | `lab-tests/evidence-20261120/` (`N1.log`, `N4-apply*.log`, `N3c-apply*.log`, 11 journal net-sync) |

Kết quả: **16 case N0–N15 + 2 bổ sung (1B, adopt-untagged): 17 PASS, 1 FAIL (N4 với tool nguyên bản — BUG-NS1), 0 SKIPPED.** Từ N4 trở đi mọi lệnh `-y` tạo network chạy qua harness `$NMW` (chỉ patch runtime `NeutronOps.extension_aliases` để ẩn alias `tag-creation`; code tool không sửa); dry-run, rollback, resume-check đều chạy tool thật `$NM`.

## 1. Bug chặn: BUG-NS1 (High)

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan100-net -y
```

```
journal: ./journals/net-sync-ca1a677c-a12d-4ade-8957-f1499a2c37df.json
[1/1] net=vlan100-net vlan=100 mtu=1400
FAILED at network 1/1  network=vlan100-net (7ac1c886-…)  subnet=-
  step        : network_creating
  reason      : BadRequestException: BadRequestException: 400: Client Error for url: http://203.0.113.128:9696/v2.0/networks, Attribute 'tags' not allowed in POST
  created     : 0 resources
ERROR: apply incomplete; journal ...   exit=4
```

Đích liệt kê extension `tag-creation` (`openstack extension list --network` có `tag-creation`, `standard-attr-tag`) nhưng `POST /v2.0/networks` với `"tags":[...]` bị Neutron 28.0.3 trả 400 (`curl` tay cũng 400 `{"NeutronError": {"type": "HTTPBadRequest", "message": "Attribute 'tags' not allowed in POST"}}`). Tool tin alias nên nhét `tags` vào body (`neutron_migrate/netsync/attrs.py:41-42` cho network, `:65-66` cho subnet; `netsync/engine.py:43` `self.tag_creation = "tag-creation" in self.exts`, `:137` chỉ `set_tags` khi **không** có alias). Hậu quả: **apply không tạo được gì** trên kolla 2026.1 OVN; journal `apply_incomplete` phải rollback để dọn (rollback 2 journal này → `already deleted`, `ROLLED BACK`, exit 0 — đúng). Đề xuất: không dựa vào alias — luôn tạo không `tags` rồi `set_tags` (đã có sẵn nhánh này), hoặc fallback khi 400 chứa `'tags' not allowed`. Có thể là bug phía Neutron 2026.1 (extension khai báo nhưng không nhận), tool vẫn cần chịu được.

Harness `lab-tests/nm-notagpost.py`; khi chạy qua harness tool in `INFO - - dest lacks 'tag-creation': tags are set right after each create` và tạo được bình thường (N4 bên dưới).

## 2. Từng case

### N0 — Chuẩn bị nguồn (PASS)

```
$O subnet set $SUB --dns-nameserver 8.8.8.8 --host-route destination=192.168.99.0/24,gateway=10.100.0.1
$O port create n0-vm4-port --network vlan100-net --fixed-ip subnet=$SUB,ip-address=10.100.0.4 --allowed-address ip-address=10.100.0.5
$O server create n0-vm4 --image cirros --flavor dhcp.tiny --port n0-vm4-port --wait                      -> ACTIVE
$O subnet create vlan100-v6 --network vlan100-net --ip-version 6 --ipv6-ra-mode slaac --ipv6-address-mode slaac --subnet-range fd64::/64
$O project create proj-a
$O network create vlan101-net --project proj-a --provider-network-type vlan --provider-physical-network physnet1 --provider-segment 101   (mtu 1400)
$O subnet create vlan101-subnet --project proj-a --network vlan101-net --subnet-range 10.101.0.0/24 --allocation-pool start=10.101.0.2,end=10.101.0.200
for v in 102 103 105 107: network vlan$v-net (vlan $v) + subnet 10.$v.0.0/24   (vlan107-subnet --no-dhcp)
```

DHCP `vlan100-net` lúc này còn `.2/.3`. Subnet v4: pool `.2-.200`, dns `8.8.8.8`, host_route `192.168.99.0/24 → 10.100.0.1`.

### N1 — Dry-run trước bước 1 (PASS)

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan100-net --dry-run
```

```
net-sync  src=http://203.0.113.211:5000  dst=http://203.0.113.128:5000  dst-physnet=physnet1  mode=dry-run
PLAN
SRC PROJECT -> DST PROJECT  NETWORK      VLAN  MTU   ACTION  SUBNET          CIDR           DHCP  SRC POOLS                DST POOL      METADATA IP  WHY NOT FIRST IP
admin -> admin              vlan100-net  100   1400  create  vlan100-subnet  10.100.0.0/24  yes   10.100.0.2-10.100.0.200  [10.100.0.6]  10.100.0.6   10.100.0.4: used by SOURCE port n0-vm4-port (compute:nova)
PLAN: 1 networks to create, 0 matched (skip), 3 warnings
WARN   vlan100-net  vlan100-v6      IPv6 subnet fd64::/64 skipped (out of scope)
WARN   vlan100-net  vlan100-subnet  source DHCP ports not relocated (run dhcp-move first): 10.100.0.2, 10.100.0.3
WARN   vlan100-net  vlan100-subnet  metadata IP 10.100.0.6 is not 10.100.0.4: 10.100.0.4: used by SOURCE port n0-vm4-port (compute:nova)
DRY-RUN: nothing changed.   exit=0
```

(`.4` VM, `.5` AAP → walk-up tới `.6`.)

### N2 — Sau bước 1 + xóa VM `.4` (PASS)

```
$NM dhcp-move --src-rc $SRC --network vlan100-net -y        -> .2->.254 (gap 7.1s), .3->.253 (gap 6.9s), WARN v6 skip, APPLIED
$O server delete n0-vm4 --wait; $O port delete n0-vm4-port
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan100-net --dry-run
```

```
admin -> admin  vlan100-net  100  1400  create  vlan100-subnet  10.100.0.0/24  yes  10.100.0.2-10.100.0.200  [10.100.0.4]  10.100.0.4  -
PLAN: 1 networks to create, 0 matched (skip), 1 warnings     (chỉ còn WARN v6)   exit=0
```

### N3 — Project mapping (PASS)

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan101-net --dry-run
  proj-a -> ?   vlan101-net  101  1400  create  vlan101-subnet  10.101.0.0/24 ... [10.101.0.4]  10.101.0.4  -
  ERROR  -  -  project 'proj-a' (c91f79a1f27941e9aca69ec2f145ead1) not found in dest; add to --project-map
  ERROR: preflight found errors; nothing changed   exit=3
(đích) $O project create proj-a-dst        -> d220519cc23b4d479c71377317296dd9
printf "proj-a: proj-a-dst\n" > /root/map.yaml
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan101-net --project-map /root/map.yaml --dry-run
  proj-a -> proj-a-dst   vlan101-net  101  1400  create ... [10.101.0.4]  10.101.0.4  -     exit=0
$NMW net-sync --src-rc $SRC --dst-rc $DST --network vlan101-net --project-map /root/map.yaml -y
  N1 network af0cd5af-…  /  N2 subnet 10.101.0.0/24 24707c41-… pool [10.101.0.4] metadata 10.101.0.4 OK  /  N3 done  / APPLIED   exit=0
```

Đích: `vlan101-net` `project_id d220519c…` (= proj-a-dst), vlan 101, mtu 1400, tag `netsync:src=e2310f97-…`; subnet pool `[10.101.0.4-10.101.0.4]`, tag `netsync:src=e7c05b10-…`; port `network:distributed` `10.101.0.4`.

### N4 — Apply (FAIL với tool thật → BUG-NS1; PASS qua harness) — bằng chứng (d)

Tool thật: xem mục 1 (exit 4, không tạo gì; rollback journal → `already deleted`). Harness:

```
$NMW net-sync --src-rc $SRC --dst-rc $DST --network vlan100-net -y
```

```
journal: ./journals/net-sync-e54f1dde-633d-4316-a721-a910098a7e21.json
[1/1] net=vlan100-net vlan=100 mtu=1400
  N1 network bfc394b7-d3e8-41dc-8c99-9095eccb6194
  N2 subnet 10.100.0.0/24 2ceaea2f-f825-4742-89d1-1576438d4aa0 pool [10.100.0.4] metadata 10.100.0.4 OK
  N3 done
APPLIED: journal ...
manual checks on dest:
  docker exec ovn_northd ovn-nbctl --no-leader-only find DHCP_Options external_ids:subnet_id=2ceaea2f-…   # expect classless_static_route with 169.254.169.254/32,10.100.0.4 and server_id=10.100.0.1
  on a dest compute with a VM of the network: ip netns exec ovnmeta-bfc394b7-… ip -br addr
exit=0
```

Kiểm trên đích (lab-ovnsync-1):

```
$O network show vlan100-net -c provider:network_type -c provider:segmentation_id -c provider:physical_network -c mtu -c tags -c shared -c port_security_enabled -c admin_state_up
  vlan / 100 / physnet1 / mtu 1400 / tags ['netsync:src=7ac1c886-8cf6-4bfa-9d39-5c8bb5a096ac'] / shared False / port_security True / admin_state_up True, project admin
$O subnet show vlan100-subnet -c allocation_pools -c enable_dhcp -c gateway_ip -c dns_nameservers -c host_routes -c tags
  [{'start': '10.100.0.4', 'end': '10.100.0.4'}] / True / 10.100.0.1 / ['8.8.8.8'] / [{'destination': '192.168.99.0/24', 'nexthop': '10.100.0.1'}] / ['netsync:src=2a10f870-…']
$O port list --network vlan100-net --long -c "Fixed IP Addresses" -c "Device Owner"
  1a1d3d17-…  10.100.0.4  network:distributed        (port duy nhất)
docker exec ovn_northd ovn-nbctl --no-leader-only find DHCP_Options external_ids:subnet_id=2ceaea2f-…
  cidr "10.100.0.0/24"
  options {classless_static_route="{169.254.169.254/32,10.100.0.4, 192.168.99.0/24,10.100.0.1, 0.0.0.0/0,10.100.0.1}", dns_server="{8.8.8.8}", lease_time="43200", mtu="1400", router="10.100.0.1", server_id="10.100.0.1", server_mac="fa:16:3e:f2:34:04"}
```

Tất cả thuộc tính khớp kỳ vọng (VLAN 100, physnet1, mtu 1400, tên, pool `[X,X]`, metadata `.4`, route metadata qua `.4`, `server_id` = gateway).

### N5 — IPAM đích cạn (PASS)

```
(đích) $O port create --network vlan100-net p-auto
  ConflictException: 409: ... No more IP addresses available on network bfc394b7-…
(đích) $O port create --network vlan100-net --fixed-ip ip-address=10.100.0.20 p-fixed20   -> 38afa8e1-… 10.100.0.20 (OK); đã xóa
```

Thêm: `server create ... --network vlan100-net` (không fixed-ip) → ERROR `NoMoreFixedIps` (nova fault) — đúng ý S7.

### N6 — Idempotent (PASS, bằng chứng (f))

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan100-net --dry-run
```

```
admin -> admin  vlan100-net  100  1400  skip (match)  vlan100-subnet  10.100.0.0/24  yes  10.100.0.2-10.100.0.200  [10.100.0.4]  10.100.0.4 (existing)  -
PLAN: 0 networks to create, 1 matched (skip), 1 warnings
Nothing to create (every selected network already matches on dest).   exit=0
```

### N7 — Match lỗi (PASS)

Đích tạo tay `m-vlan102` (VLAN 102, `10.112.0.0/24`) và `m-vlan104` (VLAN 104, `10.103.0.0/24`).

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan102-net --dry-run
  admin -> admin  vlan102-net  102  1400  error  vlan102-subnet  10.102.0.0/24 ...
  ERROR  vlan102-net  -  vlan 102 exists on dest as m-vlan102 (e1b2efe7-…) with CIDRs [10.112.0.0/24]; source has [10.102.0.0/24]   exit=3
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan103-net --dry-run
  ERROR  vlan103-net  -  cidr 10.103.0.0/24 exists on dest in m-vlan104 (vlan 104) but source vlan is 103   exit=3
```

### N8 — Crash + resume (PASS, bằng chứng (b)) + 2 biến thể adopt

Kill thật ngay sau dòng `N1 network` (journal đã ghi `network_created`):

```
python3 /root/kill-on.py "  N1 network" -- $NMW net-sync --src-rc $SRC --dst-rc $DST --network vlan105-net -y
  N1 network 92c670ec-…   KILLED SIGKILL at 20:04:04.708
journal in_progress; vlan105-net network_created 92c670ec-…; đích: network 92c670ec-… subnets [] tags ['netsync:src=5848744e-…']
$NMW net-sync --src-rc $SRC --dst-rc $DST --network vlan105-net -y
  RESUMING journal ./journals/net-sync-ef5bed48-… (status in_progress, created 2026-11-20T13:04:03.704Z)
  RESUME PLAN ... create ... [10.105.0.4]
  INFO   -  -  dest lacks 'tag-creation': tags are set right after each create     (harness)
  [1/1] N2 subnet 10.105.0.0/24 f821f359-… pool [10.105.0.4] metadata 10.105.0.4 OK / N3 done / APPLIED   exit=0
```

Adopt theo tag (giả lập crash **trước** khi journal ghi id: kill sau N1 rồi sửa journal `step=network_creating, dst.id=null`):

```
(vlan103-net) ... N1 network 7354eab4-…  KILLED; sửa journal
$NMW net-sync ... --network vlan103-net -y
  RESUMING journal ./journals/net-sync-333a44f8-…
  adopting dest network 7354eab4-… (tag netsync:src=f122c45e-…)
  N1 network 7354eab4-… / N2 subnet 10.103.0.0/24 … pool [10.103.0.4] metadata 10.103.0.4 OK / N3 done / APPLIED   exit=0
```

Adopt không tag (như trên với vlan102-net, thêm `openstack network unset --all-tag vlan102-net` trên đích):

```
  WARN adopting untagged dest network 28a8b4d8-… (same name, no subnets, created after the journal)
  N1 network 28a8b4d8-… / N2 … metadata 10.102.0.4 OK / N3 done / APPLIED   exit=0
  đích tags sau: ['netsync:src=e4345b41-…']    (tool gắn lại tag)
```

### N9 — VM đích + metadata (PASS, bằng chứng (d))

```
(đích) $O server create n9-vm --image cirros --flavor dhcp.tiny --nic net-id=<vlan100-net>,v4-fixed-ip=10.100.0.20 --key-name l2test --wait   -> ACTIVE {'vlan100-net': ['10.100.0.20']}
(đích) ip netns exec ovnmeta-bfc394b7-… ip -br -4 a     -> tapbfc394b7-d1 10.100.0.4/24 169.254.169.254/32
(đích) ip netns exec ovnmeta-bfc394b7-… ssh -i /root/.ssh/l2test cirros@10.100.0.20 ...
  ip route:   default via 10.100.0.1 ... / 169.254.169.254 via 10.100.0.4 dev eth0 / 192.168.99.0/24 via 10.100.0.1
  resolv.conf: nameserver 8.8.8.8
  curl -s -m 5 http://169.254.169.254/latest/meta-data/   -> ami-id, ami-launch-index, ... curl_rc=0 ; .../hostname -> n9-vm.novalocal
  sudo arping -I eth0 -c 2 -w 3 10.100.0.4  -> Unicast reply from 10.100.0.4 [fa:16:3e:36:a5:b2] x2
console: eth0: offered 10.100.0.20 from 10.100.0.1 / leased 10.100.0.20 for 43200 seconds
```

Từ VM nguồn `l2test-src`: `sudo arping -D -I eth0 -c 3 -w 3 10.100.0.4` → **0 response** (và `arping` thường cũng 0). Đúng với GUIDE bẫy 10: port metadata OVN là `localport`, không bao giờ ra dây — kỳ vọng "1 MAC" ở DESIGN §13.3 N9 cần sửa (**OBS-NS2**). Bù lại arping `.4` từ VM đích (cùng chassis) trả 1 MAC.

### N10 — Chung L2 (PASS)

| Chiều | Lệnh | Kết quả |
|---|---|---|
| đích → nguồn | (trong n9-vm) `ping -c 3 -W 2 10.100.0.50` | 3/3, rtt avg 4,4 ms |
| đích → nguồn DHCP mới | `ping -c 2 10.100.0.254` / `10.100.0.253` | 2/2 cả hai |
| đích → nguồn | `sudo arping -I eth0 -c 2 -w 3 10.100.0.50` | `Unicast reply from 10.100.0.50 [fa:16:3e:13:b9:0d]` x2 |
| nguồn → đích | (trong l2test-src) `ping -c 3 -W 2 10.100.0.20` ; `sudo arping -I eth0 -c 2 -w 3 10.100.0.20` | 3/3 ; reply `[fa:16:3e:51:93:76]` x2 |

### N11 — Rollback (PASS)

```
$NM net-sync --src-rc $SRC --dst-rc $DST --rollback journals/net-sync-e54f1dde-….json --dry-run
  ERROR  vlan100-net  -  network in use: 1 ports (compute:nova)
  ERROR: rollback refused; nothing changed   exit=3
$NM net-sync ... --rollback journals/net-sync-e54f1dde-….json -y        -> cùng ERROR, exit=3, journal status vẫn "applied" (R4)
(đích) $O server delete n9-vm --wait
$NM net-sync ... --rollback journals/net-sync-e54f1dde-….json -y
  R2 deleted subnet 2ceaea2f-… (10.100.0.0/24)
  R3 deleted network bfc394b7-…
  ROLLED BACK   exit=0      (đích: 0 network tên vlan100-net)
```

Sau đó tạo lại để giữ trạng thái cuối: `$NMW net-sync ... --network vlan100-net -y` → `N1 network 303d09fe-…`, `N2 subnet c56b0b7d-… pool [10.100.0.4] metadata 10.100.0.4 OK`, `N3 done`, journal `4369203e-…`. Rollback thêm 5 journal khác khi dọn (vlan101/102/103/105/107) đều `R2 … R3 … ROLLED BACK` exit 0; rollback journal `network_creating` không có gì (BUG-NS1, N13) → `already deleted`, `rolled_back`.

### N12 — Credential (PASS)

```
$NM net-sync --src-rc $SRC --network vlan105-net --dry-run
  neutron-migrate net-sync: error: the following arguments are required: --dst-rc     exit=2
cp $DST /tmp/dst-prompt.sh; sed -i 's/^export OS_PASSWORD=.*/read -sr OS_PASSWORD_INPUT; export OS_PASSWORD=$OS_PASSWORD_INPUT/' /tmp/dst-prompt.sh
env -u OS_PASSWORD $NM net-sync --src-rc $SRC --dst-rc /tmp/dst-prompt.sh --network vlan105-net --dry-run </dev/null
  ERROR: rc file /tmp/dst-prompt.sh prompts for password; export OS_PASSWORD     exit=2
$NM net-sync --src-rc $SRC --dst-rc $SRC --network vlan105-net --dry-run
  ERROR: source and dest OS_AUTH_URL are the same cloud (http://203.0.113.211:5000)     exit=3
```

### N13 — MTU (PASS)

Đích: `physical_network_mtus = physnet1:1300` trong `/etc/kolla/neutron-server/ml2_conf.ini`, `systemctl restart kolla-neutron_server-container.service`; tạo tay `m-mtu` VLAN 106 → mtu 1300.

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan103-net --dry-run
  WARN  vlan103-net  -  dest network m-mtu on physnet1 has mtu 1300 < source mtu 1400: dest may reject it     exit=0
$NMW net-sync --src-rc $SRC --dst-rc $DST --network vlan103-net -y
  FAILED at network 1/1 ... step: network_creating
  reason : dest rejected mtu 1400 for physnet1: BadRequestException: BadRequestException: 400: ... Invalid input for operation: Requested MTU is too big, maximum is 1300.; raise physical_network_mtus on dest
  created : 0 resources      exit=4   (đích: 0 network vlan103-net)
```

Thông điệp đúng, không tạo gì. Lưu ý exit 4 + journal `apply_incomplete` (cần `--rollback` để dọn, → `already deleted`), không phải exit 3 như chữ "ERROR" trong README gợi (**OBS-NS3**). Đã trả MTU 1400, restart, xóa `m-mtu`.

### N14 — Pre-existing khác quy tắc (PASS)

Đích `m-vlan102` đổi subnet thành `10.102.0.0/24` pool `.10-.200` `--dhcp` (metadata port lấy `.10`).

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan102-net --dry-run
  admin -> admin  vlan102-net  102  1400  skip (match)  vlan102-subnet  10.102.0.0/24  yes  10.102.0.2-10.102.0.254  [10.102.0.10-10.102.0.200]  10.102.0.10 (existing)  -
  WARN  vlan102-net  -               dest network with the same VLAN is named 'm-vlan102' (e1b2efe7-…)
  WARN  vlan102-net  vlan102-subnet  existing dest subnet 7b1e8efe-…: metadata IP 10.102.0.10, pool [10.102.0.10-10.102.0.200] (rule wants 10.102.0.4, pool [10.102.0.4]); not changed
  Nothing to create ...   exit=0
```

### N15 — Nguồn `enable_dhcp=False` (PASS)

```
$NMW net-sync --src-rc $SRC --dst-rc $DST --network vlan107-net -y
  ... vlan107-subnet  10.107.0.0/24  no  ...  [10.107.0.4]  10.107.0.4  -
  N1 network 32804f7e-… / N2 subnet 10.107.0.0/24 57e0c9c8-… pool [10.107.0.4] / N3 done / APPLIED
(đích) subnet: enable_dhcp False, pool [10.107.0.4-10.107.0.4]; port network:distributed f7e11e0f-… fixed_ips [] ; DHCP_Options: (không có)
(đích) $O subnet set vlan107-subnet --dhcp
  port f7e11e0f-… -> 10.107.0.4 ; DHCP_Options cidr 10.107.0.0/24 options {classless_static_route="{169.254.169.254/32,10.107.0.4, 0.0.0.0/0,10.107.0.1}", ..., server_id="10.107.0.1"}
```

### 1B — AAP phủ subnet ở nguồn (PASS, bằng chứng (e))

```
$O port create p-aap-all --network vlan105-net --allowed-address ip-address=0.0.0.0/0
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan105-net --dry-run
  ERROR  vlan105-net  vlan105-subnet  SOURCE port p-aap-all (49d4838a-…) (-): AAP 0.0.0.0/0 covers the whole subnet 10.105.0.0/24; change the port's allowed_address_pairs to specific IPs and rerun
  ERROR: preflight found errors; nothing changed   exit=3
```

## 3. Bug / quan sát

| ID | Mức | Mô tả | Repro | Nghi ngờ vị trí |
|---|---|---|---|---|
| **BUG-NS1** | **High** | Apply luôn FAIL ở `network_creating` trên đích kolla 2026.1 OVN: đích liệt kê `tag-creation` nhưng `POST /networks` có `tags` bị 400 `Attribute 'tags' not allowed in POST`; không network nào được tạo | N4 (`$NM net-sync ... --network vlan100-net -y`) | `neutron_migrate/netsync/attrs.py:41-42`, `:65-66` (nhét `tags` khi có alias); `netsync/engine.py:43`, `:137`, `:194-195` (chỉ `set_tags` khi thiếu alias). Fix: luôn tạo không `tags` rồi `set_tags`, hoặc fallback khi 400 chứa `'tags' not allowed` |
| COSM-1 | Low | Lặp tiền tố `BadRequestException: BadRequestException: 400: ...` | N4, N13 | `neutron_migrate/common.py:46-47` |
| OBS-NS2 | Info (design) | DESIGN-NETSYNC §13.3 N9 kỳ vọng `arping -D 10.100.0.4` từ VM nguồn trả 1 MAC; thực tế 0 vì metadata port OVN là `localport` (GUIDE bẫy 10). Kiểm thay bằng arping từ VM đích hoặc `ip netns exec ovnmeta-… ip -br a` | N9 | tài liệu |
| OBS-NS3 | Info | Đích từ chối MTU → exit 4 + journal `apply_incomplete` (phải `--rollback` để journal thành `rolled_back`), README/DESIGN mô tả như ERROR preflight (exit 3). Hành vi "không tạo gì" đúng | N13 | `netsync/engine.py:139-142` |
| OBS-NS4 | Info | `server create --network <net>` không fixed-ip trên đích thất bại `NoMoreFixedIps` — đúng chủ ý pool `[X,X]`, nên ghi trong README cho người vận hành (VM đích phải `--fixed-ip`/port tạo trước) | N5/N9 | tài liệu |

## 4. Trạng thái để lại

| Cloud | Trạng thái |
|---|---|
| Đích lab-ovnsync-1 | **giữ** `vlan100-net` đã sync (network `303d09fe-a8f0-474c-81b9-20030ffdff38`, subnet `vlan100-subnet` `c56b0b7d-…` pool `[10.100.0.4-10.100.0.4]`, port metadata `network:distributed` `10.100.0.4`, tag `netsync:src=7ac1c886-…`), journal `net-sync-4369203e-…`. Không VM, không network khác; project `proj-a-dst` đã xóa; `ml2_conf.ini` MTU 1400 (đã restore + restart), `m-mtu/m-vlan102/m-vlan104` đã xóa |
| Nguồn lab-ovsdhcp-1/2 | `vlan100-net` DHCP `.254/.253` (đã dời), subnet v4 có dns `8.8.8.8` + host_route `192.168.99.0/24`, subnet v6 `fd64::/64`; `dhcp-test-net6` DHCP `.254/.253`; `vlan101/102/103/105/107-net`, `proj-a`, `rules-*`, `nm-member` đã xóa; VM `l2test-src .50`, `dhcp-vm1/2` còn (chi tiết: LAB-TEST-DHCPMOVE-20261120.md §4) |
| Journal | `/root/nm-lab/journals/` trên lab-ovsdhcp-1 (19 file), bản sao `lab-tests/evidence-20261120/journals/` |

## 5. Chạy lại 2026-11-25 (commit 2f23b40)

| Mục | Giá trị |
|---|---|
| Tool | commit **`2f23b40`**, venv mới `/opt/neutron-migrate-venv-2f23b40` trên lab-ovsdhcp-1 (chi tiết cài: LAB-TEST-DHCPMOVE-20261120.md §5), `. /root/nm-env2.sh`, chạy từ `/root/nm-lab`. **Tool nguyên bản `$NM` cho mọi lệnh, không dùng harness `nm-notagpost.py`** |
| Đích | lab-ovnsync-1 `203.0.113.128` như §0; lúc bắt đầu chỉ có `vlan100-net` (sync 20/11) |
| Network test | nguồn `vlan102-net` `b2b0923f-87d7-4e54-b4d8-2cac706feab2` (`vlan102-subnet` `0e5be251-…` `10.102.0.0/24`, DHCP đã dời `.254/.253`), `vlan103-net` `a92630f2-…` `10.103.0.0/24` (N13), `vlan105-net` `44722410-…` `10.105.0.0/24` (crash/adopt) — 103/105 DHCP chưa dời (WARN mong đợi) |
| Harness | `/root/kill-before-settags.py KIND net-sync ...`: patch runtime `NeutronOps.set_tags`, tự SIGKILL ngay khi `set_tags(network, …)` được gọi lần đầu — tức **sau** `POST /networks` thành công, **trước** `PUT …/tags` (tool không in dòng nào giữa 2 bước nên `kill-on.py` không dùng được). Code tool không sửa |
| Log | bản sao ở `lab-tests/evidence-20261125/` (không commit); journal trong `/root/nm-lab/journals/` (+ `journals2/` cho test R10) |

Kết quả: **N4, N5, N6, N8-untagged (crash trước set_tags → rerun adopt + tag), rollback trạng thái chưa tag (R8), R10 (rollback journal cũ không lấy network của lần chạy sau), N13 (R9), N12/L17 (member), L1b-dst: PASS hết. BUG-NS1 hết; OBS-NS3 hết (exit 3 + `aborted`).** Quan sát mới: 2 Low về thông điệp với credential member (OBS-NS5, OBS-NS6), 1 Info (OBS-NS7).

### N4 — Apply tool thật trên vlan102-net (PASS, BUG-NS1 đã hết — R8)

Bước 1 trước: `$NM dhcp-move --src-rc $SRC --network vlan102-net -y` → `.2→.254`, `.3→.253` (LAB-TEST-DHCPMOVE §5 L2).

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan102-net --dry-run
  admin -> admin  vlan102-net  102  1400  create  vlan102-subnet  10.102.0.0/24  yes  10.102.0.2-10.102.0.200  [10.102.0.4]  10.102.0.4  -
  PLAN: 1 networks to create, 0 matched (skip), 0 warnings   exit=0
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan102-net -y
```

```
journal: ./journals/net-sync-fa04d818-d39b-4df9-9a4b-f94eb9483225.json
[1/1] net=vlan102-net vlan=102 mtu=1400
  N1 network 104fc444-b8a5-4b37-a519-743cac894479
  N2 subnet 10.102.0.0/24 7224924a-7097-4229-b822-ffcf72ef77ef pool [10.102.0.4] metadata 10.102.0.4 OK
  N3 done
APPLIED: journal ./journals/net-sync-fa04d818-….json   exit=0
```

Không còn dòng `INFO dest lacks 'tag-creation'`. Kiểm trên đích (lab-ovnsync-1):

```
$O network show vlan102-net ...   -> vlan / 102 / physnet1 / mtu 1400 / shared False / port_security True / admin_state_up True / project 0a5ad989… (admin) / tags ['netsync:src=b2b0923f-87d7-4e54-b4d8-2cac706feab2'] / created_at 2026-11-24T22:32:51Z
$O subnet show vlan102-subnet ... -> 10.102.0.0/24 / allocation_pools [{'start': '10.102.0.4', 'end': '10.102.0.4'}] / enable_dhcp True / gateway 10.102.0.1 / dns [] / host_routes [] / tags ['netsync:src=0e5be251-51ab-4714-9579-03c163fda1de']
$O port list --network vlan102-net --long   -> 17dd79f6-… 10.102.0.4 network:distributed (port duy nhất)
docker exec ovn_northd ovn-nbctl --no-leader-only find DHCP_Options external_ids:subnet_id=7224924a-…
  cidr "10.102.0.0/24"
  options {classless_static_route="{169.254.169.254/32,10.102.0.4, 0.0.0.0/0,10.102.0.1}", dns_server="{127.0.0.53}", lease_time="43200", mtu="1400", router="10.102.0.1", server_id="10.102.0.1", server_mac="fa:16:3e:41:93:c8"}
```

Thứ tự API thật (log `neutron-server-uwsgi.log` trên đích, 05:32:51–52): `POST /v2.0/networks (201)` → `PUT /v2.0/networks/104fc444-…/tags (200)` → `POST /v2.0/subnets (201)` → `PUT /v2.0/subnets/7224924a-…/tags (200)` — tags luôn PUT sau create, đúng R8.

### N5 — IPAM đích cạn (PASS)

```
(đích) $O port create --network vlan102-net p-auto
  ConflictException: 409: ... No more IP addresses available on network 104fc444-….
(đích) $O port create --network vlan102-net --fixed-ip ip-address=10.102.0.20 p-fixed20   -> 2da5b675-… 10.102.0.20 ; $O port delete p-fixed20
```

### N6 — Idempotent (PASS)

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan102-net --dry-run
  admin -> admin  vlan102-net  102  1400  skip (match)  vlan102-subnet  10.102.0.0/24  yes  10.102.0.2-10.102.0.200  [10.102.0.4]  10.102.0.4 (existing)  -
  PLAN: 0 networks to create, 1 matched (skip), 0 warnings
  Nothing to create (every selected network already matches on dest).   exit=0
```

### N8-untagged — Crash giữa create và set_tags, rerun adopt + tag (PASS — R8)

```
/opt/neutron-migrate-venv-2f23b40/bin/python /root/kill-before-settags.py network net-sync --src-rc $SRC --dst-rc $DST --network vlan105-net -y
```

```
journal: ./journals/net-sync-6d907764-b2b7-4018-bcb8-30f3d7647cd6.json
[1/1] net=vlan105-net vlan=105 mtu=1400
HARNESS: SIGKILL at 05:36:44 before set_tags(network, d3c4ece7-fe02-4a00-9aac-74969545fc26, ['netsync:src=44722410-…'])
exit=137
```

Sau kill: journal `in_progress`, `step=network_creating`, `dst.id=None`, history `network_creating 22:36:43.992Z`; `journals/.lock` 7 byte còn lại. Đích: `vlan105-net` `d3c4ece7-…` vlan 105, `tags []`, `subnets []`, `created_at 22:36:44Z` (đúng trạng thái "đã tạo, chưa tag").

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan105-net -y          # đúng lệnh cũ
```

```
RESUMING journal ./journals/net-sync-6d907764-… (status in_progress, created 2026-11-24T22:36:43.981Z)
RESUME PLAN ... vlan105-net 105 1400 create ... [10.105.0.4] 10.105.0.4
[1/1] net=vlan105-net vlan=105 mtu=1400
  WARN adopting untagged dest network d3c4ece7-fe02-4a00-9aac-74969545fc26 (same name, no subnets, created after the journal)
  N1 network d3c4ece7-fe02-4a00-9aac-74969545fc26
  N2 subnet 10.105.0.0/24 02ae19ef-04ab-4513-9372-eab948ab7ff5 pool [10.105.0.4] metadata 10.105.0.4 OK
  N3 done
APPLIED   exit=0        journal applied, step done, dst.id d3c4ece7-…
```

Đích sau: network tags `['netsync:src=44722410-…']` (tool gắn lại — log uwsgi `05:37:07 PUT /v2.0/networks/d3c4ece7-…/tags 200`), subnet `02ae19ef-…` pool `[10.105.0.4-10.105.0.4]` tags `['netsync:src=239d0539-…']`, port `network:distributed 10.105.0.4`. Dọn: `--rollback journals/net-sync-6d907764-….json -y` → `R2 deleted subnet 02ae19ef-…`, `R3 deleted network d3c4ece7-…`, ROLLED BACK, exit 0.

### Rollback trạng thái chưa tag (PASS — R8)

Chạy **trước** khi rerun ở trên (journal `6d907764` còn `network_creating`, đích có network chưa tag):

```
$NM net-sync --src-rc $SRC --dst-rc $DST --rollback journals/net-sync-6d907764-b2b7-4018-bcb8-30f3d7647cd6.json --dry-run
$NM net-sync --src-rc $SRC --dst-rc $DST --rollback journals/net-sync-6d907764-b2b7-4018-bcb8-30f3d7647cd6.json -y
```

Cả hai:

```
ROLLBACK PLAN  vlan105-net  105  d3c4ece7-fe02-4a00-9aac-74969545fc26  -  REFUSE
ERROR  vlan105-net  -  untagged dest network d3c4ece7-… (vlan105-net) may have been created by the interrupted run; if it is the network created by the interrupted run: openstack network set --tag netsync:src=44722410-9091-4798-b9da-1c0defa47b75 d3c4ece7-… and rerun; otherwise delete it
ERROR: rollback refused; nothing changed   exit=3
```

Journal vẫn `in_progress`, network trên đích còn nguyên (không xóa mù).

### R10 — Rollback journal kẹt `network_creating` không lấy network của lần chạy sau (PASS)

```
/opt/neutron-migrate-venv-2f23b40/bin/python /root/kill-before-settags.py network net-sync --src-rc $SRC --dst-rc $DST --network vlan105-net -y
  journal: ./journals/net-sync-d65b5c66-8f7d-487e-bc28-62be51c6ee0c.json     (J3)
  HARNESS: SIGKILL at 05:37:45 before set_tags(network, fb72b8d8-…)          history network_creating 22:37:45.007Z
(đích) $O network delete fb72b8d8-a6ec-4399-8762-b94db37bdf5a                 # người vận hành xóa tay network chưa tag
# chờ tới 22:39:58Z (> 120 s = ADOPT_SKEW sau bước network_creating của J3)
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan105-net --journal-dir ./journals2 -y     # lần chạy SAU, journal dir khác để không resume J3
  journal: ./journals2/net-sync-3ab14a7c-cd46-42a2-8f3f-a786cfa5c822.json    (J4)
  N1 network f0c9d3ba-86d1-47ec-acf3-010f3f1033bb / N2 subnet 10.105.0.0/24 58ba3b85-… pool [10.105.0.4] metadata 10.105.0.4 OK / N3 done / APPLIED   exit=0
$NM net-sync --src-rc $SRC --dst-rc $DST --rollback journals/net-sync-d65b5c66-8f7d-487e-bc28-62be51c6ee0c.json --dry-run
  ROLLBACK PLAN  vlan105-net  105  -  -  already deleted      exit=0
$NM net-sync --src-rc $SRC --dst-rc $DST --rollback journals/net-sync-d65b5c66-8f7d-487e-bc28-62be51c6ee0c.json -y
  [1/1] net=vlan105-net  already deleted
  ROLLED BACK   exit=0        J3 status rolled_back
(đích) vlan105-net f0c9d3ba-… vẫn còn, tags ['netsync:src=44722410-…'], subnet 58ba3b85-…      # network của J4 không bị J3 xóa
$NM net-sync --src-rc $SRC --dst-rc $DST --rollback journals2/net-sync-3ab14a7c-….json -y     -> R2/R3 deleted, ROLLED BACK (dọn)
```

Network `f0c9d3ba-…` có đúng tag `netsync:src=<vlan105 src>` + cùng VLAN nhưng `created_at` ngoài cửa sổ `network_creating ± 120 s` của J3 → J3 không nhận là của mình. Đúng R10.

### N13 — MTU bị đích từ chối (PASS, OBS-NS3 đã hết — R9)

Đích: `sed -i 's/^physical_network_mtus = physnet1:1400/physical_network_mtus = physnet1:1300/' /etc/kolla/neutron-server/ml2_conf.ini; systemctl restart kolla-neutron_server-container.service` (backup `/root/ml2_conf.ini.bak-20261125`, API lên lại sau 2 s, container thấy 1300).

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan103-net -y
```

```
journal: ./journals/net-sync-cdd7dc48-76da-4644-9666-163469607c03.json
[1/1] net=vlan103-net vlan=103 mtu=1400

ERROR at network vlan103-net (a92630f2-…): dest rejected mtu 1400 for physnet1: BadRequestException: 400: Client Error for url: http://203.0.113.128:9696/v2.0/networks, Invalid input for operation: Requested MTU is too big, maximum is 1300.; raise physical_network_mtus on dest
  nothing was created on dest; journal ./journals/net-sync-cdd7dc48-….json marked 'aborted' (no rollback needed)
  fix the cause and rerun the same command
ERROR: dest rejected the create before anything was created; nothing changed
exit=3
```

Journal `status: aborted`, `step network_creating`, `dst.id None`; đích **không** có `vlan103-net` (chỉ `vlan100-net`, `vlan102-net`). Tiền tố lớp một lần (COSM-1 hết). Sau đó:

- `$NM net-sync ... --network vlan103-net --dry-run` → `PLAN: 1 networks to create`, không RESUMING, không conflict, exit 0 (journal aborted không chặn).
- `$NM net-sync ... --rollback journals/net-sync-cdd7dc48-….json --dry-run` → `vlan103-net 103 - - nothing created (journal aborted)`, exit 0.

Sửa MTU: `cp /root/ml2_conf.ini.bak-20261125 /etc/kolla/neutron-server/ml2_conf.ini; systemctl restart kolla-neutron_server-container.service` → `diff` giống hệt bản gốc (1400), container thấy 1400.

```
$NM net-sync --src-rc $SRC --dst-rc $DST --network vlan103-net -y        # đúng lệnh cũ
  journal: ./journals/net-sync-a7a62f11-9d92-43ad-a912-8faa58e8bb5a.json   (journal MỚI, không resume cái aborted)
  N1 network 5d2d1fa1-1a31-4747-8fcd-2b78d3a2d18b / N2 subnet 10.103.0.0/24 48dfc250-… pool [10.103.0.4] metadata 10.103.0.4 OK / N3 done
  APPLIED   exit=0
(đích) vlan103-net 5d2d1fa1-… mtu 1400 vlan 103 tags ['netsync:src=a92630f2-…']; subnet pool [10.103.0.4-10.103.0.4] tags ['netsync:src=c1d8b8d8-…']
```

Dọn: `--rollback journals/net-sync-a7a62f11-….json -y` → R2/R3 deleted, ROLLED BACK.

### N12/L17 — credential member (PASS về mã thoát; 2 quan sát thông điệp)

User `nm-member` (member project `admin`) trên nguồn → `/root/member-openrc.sh`; `nm-member-dst` (member project `admin`) trên đích → `/root/member-dst-openrc.sh`.

| # | Lệnh | Kết quả |
|---|---|---|
| c | `$NM net-sync --src-rc /root/member-openrc.sh --dst-rc $DST --network vlan102-net --dry-run` | PLAN `5716d1dcee5a4ca693d579c22e1a9e01 -> admin  vlan102-net  -  1400  error`, `ERROR vlan102-net - source network type None not supported (only vlan/flat)`, `ERROR: preflight found errors; nothing changed`, **exit=3**, không traceback. Nguyên nhân thật: member không thấy `provider:*` (policy ẩn → `None`), không thấy tên project; tool không nhận ra là thiếu quyền (**OBS-NS5**) |
| d | `$NM net-sync --src-rc $SRC --dst-rc /root/member-dst-openrc.sh --network vlan102-net -y` | `admin -> ?  vlan102-net ... skip (match)`; `ERROR - - project 'admin' (5716d1dc…): identity API forbidden (403) in dest`; `WARN - - dest has no alive 'OVN Controller agent' / 'OVN Controller Gateway agent': ...`; `ERROR: preflight found errors; nothing changed`, **exit=3**, không traceback. Exit đúng nhưng WARN "no alive OVN agent" là giả (member không list được agent) (**OBS-NS6**) |
| e | `$NM net-sync --src-rc /root/member-openrc.sh --dst-rc /root/member-dst-openrc.sh --rollback journals/net-sync-fa04d818-….json --dry-run` | ROLLBACK PLAN `vlan102-net 102 104fc444-… 7224924a-… delete 1 subnet(s) + network`, `DRY-RUN: nothing changed`, **exit=0** — member (owner project admin) thấy đủ network/subnet/port nên rollback không cần admin; không chạy `-y` với member |

Dọn: `$O user delete nm-member` (nguồn), `$O user delete nm-member-dst` (đích), xóa 2 file rc.

### L1b-dst — rc đích hỏi mật khẩu, tty EOF (PASS — R14)

```
python3 /root/pty-answer.py eof -- $NM net-sync --src-rc $SRC --dst-rc /tmp/dst-prompt.sh --network vlan102-net --dry-run
  OS_PASSWORD for /tmp/dst-prompt.sh:
  ERROR: rc file /tmp/dst-prompt.sh prompts for password but none could be read from the terminal (EOF); export OS_PASSWORD
  exit=2
```

### Quan sát mới

| ID | Mức | Mô tả | Repro | Nghi ngờ vị trí |
|---|---|---|---|---|
| OBS-NS5 | Low | `--src-rc` member: Neutron ẩn `provider:*` (trả `None`, không 403) và Keystone không cho list project → tool báo `source network type None not supported (only vlan/flat)` và in project id thay tên; exit 3 đúng nhưng thông điệp dẫn sai hướng. Gợi ý: `provider:network_type is None` → ERROR `admin credentials required on the source cloud (provider attributes hidden by policy)` | L17c | `netsync/planner.py` (kiểm type), `netsync/command.py` (resolve project) |
| OBS-NS6 | Low | `--dst-rc` member: ERROR `identity API forbidden (403) in dest` đúng, nhưng kèm WARN giả `dest has no alive 'OVN Controller agent'...` vì `GET /agents` trả rỗng cho member; nên bỏ WARN khi đã có ERROR 403, hoặc gộp thành `admin credentials required on the dest cloud` | L17d | `netsync/planner.py` P2 |
| OBS-NS7 | Info | Subnet nguồn không `dns_nameservers` → OVN `DHCP_Options` trên đích `dns_server="{127.0.0.53}"` (resolver của chassis, hành vi OVN/Neutron mặc định); với OVS nguồn VM dùng IP DHCP làm DNS. Nên ghi ở README/IMPACT: không có `dns_nameservers` thì DNS sau migrate đổi nguồn | N4 vlan102 | tài liệu |

### Trạng thái để lại (25/11)

| Cloud | Trạng thái |
|---|---|
| Đích lab-ovnsync-1 | **giữ** `vlan100-net` (`303d09fe-…`, như §4) và **`vlan102-net` `104fc444-b8a5-4b37-a519-743cac894479`** (VLAN 102, physnet1, mtu 1400, subnet `vlan102-subnet` `7224924a-…` pool `[10.102.0.4-10.102.0.4]`, port `network:distributed` `10.102.0.4`, tag `netsync:src=b2b0923f-…`, journal `net-sync-fa04d818-…`). Không VM, `vlan103/105-net` đã rollback (0 network tên đó), user `nm-member-dst` đã xóa, `ml2_conf.ini` MTU 1400 (restore từ backup, neutron_server đã restart, container thấy 1400), backup `/root/ml2_conf.ini.bak-20261125` còn |
| Nguồn lab-ovsdhcp-1/2 | `vlan102-net` DHCP `.254/.253` (đã dời), `vlan100-net` như cũ; `vlan103-net`, `vlan105-net`, `nm-member`, rc tạm đã xóa (chi tiết: LAB-TEST-DHCPMOVE-20261120.md §5) |
| Journal | `/root/nm-lab/journals/` 27 file (8 mới: dhcp-move `c5884ffd` rolled_back, `316cd2bd` applied, `ede0ac92` rolled_back; net-sync `fa04d818` applied, `cdd7dc48` aborted, `a7a62f11` rolled_back, `6d907764` rolled_back, `d65b5c66` rolled_back), `/root/nm-lab/journals2/net-sync-3ab14a7c-…` rolled_back |
