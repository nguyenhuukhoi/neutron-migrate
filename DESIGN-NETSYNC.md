# DESIGN — `net-sync` (đồng bộ network/subnet IPv4 từ cloud ML2/OVS sang cloud ML2/OVN cùng VLAN)

- Ngày: 2026-11-20 (bản 3: quy tắc IP metadata = **bỏ 3 IP đầu, lấy IP kế tiếp đặt được**) · Người thiết kế: Fable 5 (high) · Trạng thái: **thiết kế, chưa code**. Bước 1 (dời IP DHCP trên cloud nguồn): [DESIGN-V2.md](DESIGN-V2.md). Cùng package `neutron_migrate/` (DESIGN-V2 §13.1).
- Nguồn = OpenStack 2026.1 kolla, ML2/OVS + neutron-dhcp-agent. Đích = OpenStack 2026.1 kolla, **ML2/OVN** (`enable_distributed_floating_ip=True`, `ovn_metadata_enabled=True`). Hai cloud **chung VLAN vật lý** (cùng L2 mỗi VLAN), physnet `physnet1` ở cả hai. Cred admin ở cả hai. **Chỉ IPv4.**
- Nguồn trích dẫn: `neutron` stable/2026.1 (`6bdc1a4`), `nlib` 5.2.0, `sdk` 4.24.0. **[SRC]/[TN]/[SL]** như DESIGN-V2.
- Mục đích chung (user): bước 1 dời port DHCP-agent nguồn lên cuối subnet để **giải phóng các IP thấp** trên L2 chung; bước 2 tạo network/subnet trên đích và **bảo đảm port `network:distributed` (metadata OVN) nhận IP thấp kế tiếp sau 3 IP đầu** (thường `.4`).

## 0. Phạm vi và quyết định (user chốt)

| # | Quyết định | Mục |
|---|---|---|
| S1 | Chọn network nguồn theo `--project`/`--network` như bước 1; tạo trên đích: cùng **name**, `provider:network_type`, `provider:segmentation_id`, `provider:physical_network=physnet1`; subnet IPv4 copy CIDR, gateway_ip, allocation_pools, dns_nameservers, host_routes, enable_dhcp; network copy `shared`, `router:external` | §5 |
| S2 | Đích đã có network khớp (**VLAN + CIDR**) → skip; VLAN khớp CIDR khác / CIDR khớp VLAN khác → ERROR preflight | §4 |
| S3 | Project đích = cùng **tên**; không có → ERROR yêu cầu mapping YAML `src: dst` (tên/ID); mapping ghi đè | §3 |
| S4 | Preflight; `--dry-run`/`-y` bắt buộc; journal + rerun tự tiếp + rollback thủ công (xóa **chỉ** thứ tool tạo, chỉ khi không có port ngoài port Neutron/OVN tự tạo) | §8 |
| S5 | Cred từ rc file `--src-rc`/`--dst-rc` (DESIGN-V2 §12) | §11 |
| S6 | **IP metadata đích**: bắt đầu từ `network_address + 1 + N` (`--metadata-skip-first N`, mặc định 3 → `.4`), **đi lên** tới IP đầu tiên đặt được = trong CIDR, ≠ gateway, ≠ broadcast, không dùng ở **NGUỒN** (fixed IP + allowed_address_pairs mọi port trên network), không dùng ở **ĐÍCH**, không trong `--exclude`. Preflight ERROR chỉ khi không còn IP; WARN khi IP chọn ≠ network+4 kèm `WHY NOT FIRST IP`. Walk-up sorted + bisect | §7 |
| S7 | Subnet IPv6 nguồn → skip + WARN, network vẫn tạo với subnet v4; network chỉ có v6 → skip network + WARN | §5.2 |
| S8 | Bước 1 chưa chạy cho network (DHCP nguồn chưa ở đích bước 1) → **WARN** (không ERROR); nếu DHCP nguồn còn chiếm `.4` thì quy tắc S6 tự đi lên `.5` và WARN | §6 P7 |
| S9 | Network đích đã có (skip-match): chỉ **báo** IP metadata hiện tại, WARN nếu ≠ quy tắc S6; không sửa | §4 |

## 1. Hành vi Neutron OVN / SDK làm nền (đã đối chiếu source)

### 1.1 Port metadata OVN và DHCP native

| Sự kiện | Hành vi | Nguồn |
|---|---|---|
| `POST /networks` trên OVN | `create_network_postcommit` → `ovn_client.create_network`: logical switch + localnet port; rồi **`create_metadata_port`** ngay (nếu `ovn_metadata_enabled`): port `device_owner=network:distributed`, `device_id=ovnmeta-<net_id>`, fixed_ips = `{subnet_id}` cho mỗi subnet `enable_dhcp` (network mới → `[]`) | `plugins/ml2/drivers/ovn/mech_driver/mech_driver.py:736-748`; `ovsdb/ovn_client.py:2197-2215, 2879-2900`; `conf/plugins/ml2/drivers/ovn/ovn_conf.py:149, 412-413` |
| Chỉ **một** metadata port/network; `create_metadata_port` **tái dùng** port có sẵn | `_find_metadata_port` `limit=1`; `create_metadata_port` return port tìm được (2884-2886); `ovn_db_sync._sync_metadata_ports` **xóa** port thừa | `ovn_client.py:2859-2870, 2879-2886`; `ovsdb/ovn_db_sync.py:1061-1121` (1093-1100) |
| `POST /subnets` `enable_dhcp=True` (v4) | `create_subnet` → `update_metadata_port(subnet)`: subnet chưa có trong port → `update_port(fixed_ips += {subnet_id})` → IPAM **tự cấp từ pool** (ngẫu nhiên, không đoán được) | `ovn_client.py:2672-2680, 2902-2970` (2932-2938); `ipam/drivers/neutrondb_ipam/driver.py:161-216` (213-216 `random.sample`) |
| `POST /subnets` `enable_dhcp=False` | không đụng metadata port, không tạo DHCP_Options | `ovn_client.py:2672-2680` |
| `PUT /subnets` | `update_metadata_port(subnet)` chỉ **thêm/bớt** entry theo enable_dhcp, **không đổi IP đã có**; rồi `_modify_subnet_dhcp_options` → `_enable_subnet_dhcp_options` nếu bật lần đầu | `ovn_client.py:2694-2712, 2682-2692, 2590-2624` |
| Nội dung DHCPv4 options | `server_id = gateway_ip or metadata_port_ip` (server-id = **gateway**); `router = gateway`; `server_mac` ngẫu nhiên, giữ nguyên khi update; `classless_static_route = {169.254.169.254/32,<metadata_port_ip>, host_routes…, 0.0.0.0/0,gw}` | `ovn_client.py:2492-2554` (2493-2498, 2506-2508, 2519-2523, 2531-2546); `2626-2637` |
| `_find_metadata_port_ip` | đọc fixed_ip của metadata port **tại lúc tính options** | `ovn_client.py:2872-2877` |
| DHCP_Options **không** tự tính lại khi metadata port đổi IP | chỉ `update_subnet` → `_update_subnet_dhcp_options` | `ovn_client.py:2626-2642` |
| Đổi `fixed_ips` metadata port | `update_port_postcommit` → `ovn_client.update_port`: LSP `addresses` + `external_ids[neutron:cidrs]` | `mech_driver.py:939-962, 1024`; `ovn_client.py:696-760, 560-567` |
| ovn-metadata-agent | `PortBindingUpdatedEvent._is_localport_ext_ids_update`: `neutron:cidrs` của localport đổi → re-provision `ovnmeta-<net>`; namespace chỉ dựng trên chassis có VM của network | `agent/ovn/metadata/agent.py:153-175, 695-757` (714-728) |
| `allowed_address_pairs` trùng IP metadata → 400 | | `mech_driver.py:651-703` |
| Fixed IP tự chọn: chỉ kiểm unique + trong CIDR (v4 ≠ network ≠ broadcast); **không kiểm pool**; 409 nếu đã cấp | | `ipam/drivers/neutrondb_ipam/driver.py:137-155, 231-243`; `ipam/utils.py:20-26`; `ipam/exceptions.py:34-35` |
| Pool update tự do (trong CIDR, không chồng, không chứa gateway) | | `db/ipam_backend_mixin.py:172-186, 296-330, 460-466` |
| OVN type hỗ trợ `flat, vlan, geneve, vxlan, local`; `vlan_transparent` → `vlan-passthru` | | `mech_driver.py:614-619`; `ovn_client.py:2151-2153` |
| Xóa network: từ chối nếu còn port ngoài `AUTO_DELETE_PORT_OWNERS = [network:dhcp, network:distributed, network:floatingip_agent_gateway]`; port auto-delete xóa cùng. Xóa subnet: từ chối nếu còn allocation ngoài nhóm đó | | `db/db_base_plugin_v2.py:569-592, 1135-1137`; `common/_constants.py:85-87` |
| Tags khi tạo: ext `tag-creation`; không có → `PUT /…/tags` | | nlib `api/definitions/tag_creation.py:23`; sdk `_proxy.py:1574-1600, 7907` |

### 1.2 SDK (ngoài DESIGN-V2 §1.4)

| Gọi | Nguồn (sdk) |
|---|---|
| `create_network(name=, provider_network_type=, provider_physical_network=, provider_segmentation_id=, is_shared=, is_router_external=, is_port_security_enabled=, description=, is_vlan_transparent=, project_id=, tags=)` | `_proxy.py:3160-3170`; `network.py:30-48, 62-122` |
| `create_subnet(network_id=, ip_version=4, cidr=, gateway_ip=None|str, allocation_pools=, dns_nameservers=, host_routes=, is_dhcp_enabled=False, service_types=, description=, project_id=)` — `gateway_ip=None` gửi `null` **[TN venv]** | `_proxy.py:7597-7607`; `subnet.py:54-96` |
| `update_subnet(subnet, is_dhcp_enabled=True)` · `delete_subnet(subnet, ignore_missing=False)` · `delete_network(network, ignore_missing=False)` | `_proxy.py:7714, 7608-7635, 3171-3185` |
| `ports(network_id=, device_owner='network:distributed')` · `update_port(port, if_revision=, fixed_ips=…)` | `_proxy.py:4154-4193` |
| `set_tags(resource, tags)` · `find_extension('tag-creation')` · `agents(agent_type='OVN Controller agent')` | `_proxy.py:7907, 1574, 598` |

## 2. Kiến trúc

```
cli(net-sync) ─► rc.load(src) + rc.load(dst) ─► selection(src) ─► inventory(src nets/subnets/ports; dst nets/subnets/ports theo VLAN & CIDR; projects)
      │                                                                                                              │
      └── journal (resume/lock) ◄──────── engine (per-network state machine, ghi đích) ◄──── preflight + plan (mapping, match, metadata IP)
                                              │ neutron_ops(src) / neutron_ops(dst)
                                              └ display
```

Modules riêng `netsync/{mapping,match,attrs,metadata_ip,preflight,planner,engine}.py`; dùng chung `rc, journal, display, ipplan, neutron_ops`. Đơn vị thực thi = **một network nguồn**. Tuần tự.

## 3. Project mapping (S3)

| Bước | Thiết kế |
|---|---|
| Nguồn | project_id network → tên qua `identity.find_project` (nguồn) |
| `--project-map FILE` (YAML `src: dst`, tên hoặc ID) | key resolve ở nguồn, value ở đích; không thấy/ambiguous → ERROR |
| Không có mapping | `identity.find_project(name)` đích, cùng tên domain nếu domain nguồn ≠ `Default`; không có/nhiều → ERROR `project '<name>' (<src id>) not found in dest; add to --project-map` |
| Journal | `project_map_resolved {src_id: dst_id}` + sha256 file mapping |

## 4. Khớp network đích (S2, S9)

Khóa VLAN = `(network_type, physical_network, segmentation_id)`; `flat` → `(flat, physnet1)`. CIDR chuẩn hóa bằng `ipaddress.ip_network(strict=False)`.

| Đích | Kết quả |
|---|---|
| Không network cùng khóa, không subnet trùng CIDR trên physnet1 | **CREATE** |
| Network cùng khóa, tập CIDR v4 == nguồn (sau khi bỏ v6) | **SKIP (match)**; tên khác → WARN; **báo IP metadata hiện tại** mỗi subnet, WARN nếu ≠ IP quy tắc S6 (không sửa) |
| Cùng khóa, tập CIDR khác | **ERROR** `vlan <id> exists on dest as <name> (<id>) with CIDRs […]; source has […]` — trừ network do **journal hiện tại** tạo (resume) |
| Subnet cùng CIDR ở network khác khóa | **ERROR** `cidr … exists on dest in <name> (vlan X) but source vlan is Y` |
| Nguồn > 1 segment, type ∉ {vlan, flat}, vlan không có segmentation_id | **ERROR** |

## 5. Thuộc tính copy

### 5.1 Network

| Thuộc tính | Quyết định | Lý do |
|---|---|---|
| `name`, `provider:network_type`, `provider:segmentation_id`, `shared`, `router:external`, `admin_state_up` | copy; `provider:physical_network` = `--dst-physnet` (mặc định `physnet1`) | S1 |
| `port_security_enabled` | copy | mặc định cho port mới; cùng chính sách với nguồn |
| `description` | copy nguyên | marker đặt ở tags |
| `tags` | copy + thêm `netsync:src=<src net id>` | khóa idempotent/adopt khi resume, bằng chứng "do tool tạo" khi rollback |
| `mtu` | **không gửi**; sau tạo so với nguồn → WARN nếu lệch; `--copy-mtu` ép gửi (400 nếu > max physnet đích) | MTU suy từ `global_physnet_mtu`/`physical_network_mtus` của đích (`conf/plugins/ml2/config.py:53-61`; `plugins/ml2/plugin.py:1167`); VLAN không overhead; lệch = lỗi cấu hình ml2_conf |
| `vlan_transparent` | copy nếu True; đích thiếu ext → ERROR | `ovn_client.py:2151-2153` |
| `dns_domain` | copy nếu non-empty và đích có ext `dns-domain-ports`; không thì WARN | |
| `availability_zone_hints`, `is_default`, `qos_policy_id` | không copy (qos → WARN) | OVN không dùng AZ hint cho network; ID policy khác cloud |

### 5.2 Subnet (IPv4)

| Thuộc tính | Quyết định |
|---|---|
| `name`, `cidr`, `ip_version=4`, `gateway_ip` (kể cả `null`), `allocation_pools` (copy nguyên, **không đổi**), `dns_nameservers`, `host_routes`, `service_types`, `description`, tags (+`netsync:src=<src subnet id>`) | copy |
| `enable_dhcp` | tạo với `False`; bật ở bước N4 nếu nguồn `True` (§7.3) |
| `subnetpool_id` → không copy (WARN); `segment_id` ≠ null → ERROR (routed) | |
| IPv6 | skip + WARN (S7) |

## 6. Preflight (ERROR → exit 3, chưa ghi gì)

| # | Kiểm | Mức |
|---|---|---|
| P0 | Nạp 2 rc; `OS_AUTH_URL` nguồn == đích → ERROR "src and dst are the same cloud" | ERROR |
| P1 | Admin cả hai (`agents()` 403 → ERROR) | ERROR |
| P2 | Đích là OVN: có agent `OVN Controller agent`; không → WARN "metadata step skipped if no network:distributed port appears" | WARN |
| P3 | Selection nguồn (DESIGN-V2 F2-F4) | ERROR |
| P4 | Network nguồn: type ∈ {vlan, flat}, 1 segment; physnet nguồn ≠ physnet1 → WARN | ERROR/WARN |
| P5 | Khớp đích (§4) | ERROR |
| P6 | Project mapping (§3) | ERROR |
| P7 | Bước 1: port `network:dhcp` nguồn trên subnet v4 không ở IP ≥ `last_usable − 8` → WARN "source DHCP ports not relocated (run dhcp-move first)" | WARN |
| P8 | IP metadata (§7.2) tính được cho mọi subnet v4 `enable_dhcp` của nguồn; không có → ERROR; ≠ network+1+N → WARN kèm `WHY NOT FIRST IP` | ERROR/WARN |
| P9 | Ext đích: `provider`, `tag-creation` (không có → `set_tags`), `vlan-transparent`/`dns-domain-ports` nếu cần | ERROR/WARN |
| P10 | Journal dở cùng selection → resume; khác selection cùng network nguồn → ERROR | ERROR |
| P11 | Subnet v6 → WARN skip; network chỉ v6 → WARN skip | WARN |
| P12 | Quota đích (network/subnet/port) ≥ số cần tạo | WARN |
| P13 | Pool: đếm IP nguồn đang dùng nằm trong pool đích (= pool nguồn) → WARN số lượng (IPAM đích không biết IP sống bên nguồn; ngoài phạm vi tool, xem §16) | WARN |

## 7. IP port metadata OVN trên đích (S6)

### 7.1 Vì sao phải đặt tường minh

`ovnmeta-<net>` trên mỗi compute đích mang IP metadata và trả lời ARP; nếu để OVN tự cấp, IPAM đích bốc **ngẫu nhiên trong pool** (`neutrondb_ipam/driver.py:213-216`) → không đoán được, có thể trùng IP VM đang sống bên nguồn. DHCP native OVN dùng `server_id = gateway` (`ovn_client.py:2498`) nên chỉ metadata port chiếm IP. Vì vậy tool **chọn và ghim** IP theo S6, không dựa vào thứ tự pool (phương án (d) loại: pool copy từ nguồn, không đổi, và IPAM không cấp tuần tự).

### 7.2 Quy tắc chọn (walk-up)

```
occupied_union[subnet] = fixed IPs + aap (IP/CIDR) mọi port NGUỒN trên network nguồn
                       ∪ fixed IPs + aap mọi port ĐÍCH trên network đích (nếu có — resume/match)
                       ∪ {gateway_ip} ∪ --exclude                                     # cùng build_occupied của ipplan
runs = merge_runs(occupied_union)                                                   # sorted (lo,hi)
c = network_address + 1 + N          # N = --metadata-skip-first (3) → .4
while c <= last_usable(net):         # v4: broadcast-1
    i = bisect(runs, c); if c not in runs[i]: return c
    c = runs[i].hi + 1               # nhảy qua cả dãy bị chiếm
return None → ERROR "no assignable address for metadata port in <cidr>"
```

`why_not_first` (cột `WHY NOT FIRST IP`, chỉ giải thích `network+1+N`): `-` khi chọn đúng; `10.0.0.4: used by SOURCE port <name|uuid> (network:dhcp)` · `… used by DEST port …` · `… allowed_address_pair of SOURCE port …` · `… gateway` · `… excluded by --exclude`. Tái dùng `ipplan.build_occupied`, thêm trường `cloud ∈ {src,dst}` vào rec; `ipplan.pick_up(net, occ, start)` là hàm mới cạnh `pick` (walk-down).

### 7.3 Cách ghim IP — so sánh và chọn

| Phương án | Kết quả | Vấn đề |
|---|---|---|
| (a) subnet `enable_dhcp=True` → IPAM cấp IP ngẫu nhiên → `update_port` về IP chọn | DHCP_Options đã ghi `classless_static_route` với IP ngẫu nhiên và **không tự tính lại** (`ovn_client.py:2626-2642`) → phải "touch" subnet | cấp IP thừa (có thể đang sống bên nguồn); thêm bước |
| (b) tạo trước port `network:distributed` `device_id=ovnmeta-<net>` với IP chọn | không thể trước network (cần network_id); sau `create_network` thì metadata port **đã tồn tại** (`ovn_client.py:2214`) — port thứ 2 bị `ovn_db_sync` xóa, `limit=1` chọn không xác định | loại |
| **(c) CHỌN**: `create_network` (OVN tự tạo metadata port, fixed_ips `[]`) → `create_subnet(enable_dhcp=False)` → `update_port(metadata_port, fixed_ips += {subnet_id, ip_address=chosen})` → `update_subnet(is_dhcp_enabled=True)` | tạo subnet không đụng metadata port (2672-2680); update port chỉ kiểm unique + trong CIDR (`driver.py:137-155`), ngoài pool OK; bật DHCP: `update_metadata_port` thấy subnet đã có trong port → **không đổi** (2932-2938); `_enable_subnet_dhcp_options` → `_find_metadata_port_ip` = IP chọn (2493, 2872-2877) → `classless_static_route` đúng ngay lần đầu | không cấp IP thừa, không touch |
| (d) dựa thứ tự pool | IPAM ngẫu nhiên (213-216) | loại |

Nguồn `enable_dhcp=False` cho subnet nào thì subnet đó không có IP metadata (giống hành vi OVN, 2932-2938) → cột `METADATA IP` = `-` (dhcp disabled).

### 7.4 Race và vì sao (c) an toàn

| Cửa sổ | Phân tích |
|---|---|
| Giữa `create_subnet` và `update_port` ghim | Network vừa do tool tạo, subnet `enable_dhcp=False` → OVN không tự cấp IP metadata; port duy nhất là metadata port (`[]`). Chỉ người dùng của project đích (hoặc mọi người nếu `shared`) tạo port tay trong vài giây này mới chiếm được IP — khi đó `update_port` nhận 409 `IpAddressAlreadyAllocated` → tool **walk-up lại một lần** (M4), WARN; vẫn 409 → FAILED |
| `--dry-run` → `-y` | occupied_union tính lại ngay trước apply (re-inventory) |
| Sau ghim | IP đã allocate trong DB đích → IPAM đích không cấp cho ai khác; bên nguồn: IP không nằm trong occupied nguồn lúc chọn, nhưng IPAM nguồn **vẫn có thể** cấp nó sau này (nếu trong pool nguồn) → §16 (ngoài phạm vi, chỉ WARN P13) |
| Metadata agent | nhận IP qua `neutron:cidrs` (`agent.py:153-175`); chưa có VM thì chưa dựng namespace → không có frame ra dây tới khi VM đích đầu tiên bind |

### 7.5 Verify sau tạo

API: metadata port `fixed_ips` chứa **đúng một** entry cho subnet đó và `ip_address == chosen`; subnet `enable_dhcp` == nguồn; không có port `network:distributed` thứ 2. Sai → FAILED (không tự sửa ngoài 1 lần replan ở 7.4). Không đọc được NB qua API → in lệnh kiểm tay: `docker exec ovn_northd ovn-nbctl --no-leader-only find DHCP_Options external_ids:subnet_id=<dst subnet>` (kỳ vọng `classless_static_route` chứa `169.254.169.254/32,<chosen>`, `server_id=<gateway>`); khi có VM: `ip netns exec ovnmeta-<dst net> ip -br addr`.

Đích tắt `ovn_metadata_enabled` (không thấy port `network:distributed` sau tạo network) → WARN, bỏ bước ghim, bật DHCP bình thường.

## 8. Thứ tự bước, journal, resume, rollback

### 8.1 Bước (apply, trên đích)

| Bước | Hành động | Ghi journal | Kiểm sau |
|---|---|---|---|
| N0 `pending` | — | — | — |
| N1 `network_created` | `create_network(... tags=[…,'netsync:src=<src id>'])` (không `tag-creation` → `set_tags` ngay) | `step=network_creating` **trước** khi gọi; xong `dst_network_id` | re-get; `ports(network_id, device_owner='network:distributed')` → `metadata_port_id` / `has_metadata_port` |
| N2 `subnets_created` | mỗi subnet v4: `create_subnet(is_dhcp_enabled=False, …)` | per-subnet `dst_subnet_id` | re-get CIDR/gateway/pools |
| N3 `metadata_ip_set` | nếu `has_metadata_port`: với subnet nguồn `enable_dhcp=True`: re-inventory occupied, chọn lại (phải == plan, khác → WARN), `update_port(mport, if_revision, fixed_ips=existing + [{subnet_id, ip_address}])`; 409 → walk-up lại 1 lần | per-subnet `metadata_ip` | re-get fixed_ips chứa đúng cặp |
| N4 `dhcp_enabled` | subnet nguồn `enable_dhcp=True`: `update_subnet(is_dhcp_enabled=True)` | per-subnet `dhcp_enabled` | re-get; metadata fixed_ips **không đổi** |
| N5 `done` | verify §7.5; so `mtu` → WARN | `step=done` | |
| `skipped` | match §4 | ghi IP metadata hiện tại + WARN nếu ≠ quy tắc | |
| `error` | | journal `apply_incomplete`, exit 4 | |

409 khi `create_subnet` (CIDR chồng vừa xuất hiện) → ERROR, không replan.

### 8.2 Reconcile khi rerun

Selection chuẩn hóa = {src auth_url+project, dst auth_url+project, src network IDs, sha256(project-map), `--metadata-skip-first`, `--exclude`}.

| Journal step | Quan sát đích | Hành động |
|---|---|---|
| `network_creating` | network cùng khóa VLAN có tag `netsync:src=<src id>` → adopt; không tag nhưng `name == src` ∧ 0 subnet ∧ `created_at ≥ journal.created_at` → adopt + WARN; khác → ERROR thủ công | tránh tạo đôi |
| `network_created` | network theo id tồn tại | N2 cho subnet chưa `dst_subnet_id` (CIDR đã có trên network ta → adopt) |
| `subnets_created` | | N3 cho subnet chưa `metadata_ip`; metadata port **đã có IP khác** trên subnet (ai đó bật DHCP tay) → ERROR, không ghi đè |
| `metadata_ip_set` | | N4 cho subnet chưa `dhcp_enabled` |
| `dhcp_enabled` | | N5 |
| bất kỳ | resource theo id **không còn** | ERROR "dest resource deleted outside tool" |

### 8.3 Rollback (`--rollback JOURNAL -y`, ngược thứ tự)

| Bước | Điều kiện | Hành động |
|---|---|---|
| R1 | network theo `dst_network_id` **và** tag `netsync:src=<src id>` | port trên network chỉ được ∈ `{network:distributed, network:dhcp}` (nhóm Neutron tự tạo/tự xóa, `_constants.py:85-87`); có port khác → **từ chối** `network in use: <n> ports (<owners>)`, exit 5 |
| R2 | | `delete_subnet` từng `dst_subnet_id` (Neutron tự từ chối nếu còn allocation ngoài nhóm, `db_base_plugin_v2.py:1135-1137`) |
| R3 | | `delete_network` — metadata port auto-delete (`db_base_plugin_v2.py:569-592`) |
| | network `skipped` (pre-existing) | `SKIP (pre-existing)` |

### 8.4 Journal schema

```json
{ "schema": 2, "tool": "net-sync", "transaction_id": "...", "status": "...", "created_at": "...",
  "src": {"auth_url": "...", "project_name": "..."}, "dst": {"auth_url": "...", "project_name": "..."},
  "selection": {"project_ids": [...], "network_ids": [...], "project_map_sha256": "...", "metadata_skip_first": 3, "exclude": [...]},
  "project_map_resolved": {"<src pid>": "<dst pid>"},
  "networks": [ {
    "src": {"id": "...", "name": "...", "project_id": "...", "vlan": 2019, "type": "vlan", "physnet": "physnet1"},
    "dst": {"id": null, "project_id": "...", "name": "...", "mtu_src": 1500, "mtu_dst": null, "has_metadata_port": null, "metadata_port_id": null},
    "subnets": [ {"src_id": "...", "cidr": "10.0.0.0/24", "gateway_ip": "10.0.0.1", "enable_dhcp": true, "dst_id": null,
                  "metadata_ip": "10.0.0.4", "why_not_first": "-", "metadata_ip_actual": null,
                  "step": "pending|created|metadata_ip_set|dhcp_enabled"} ],
    "apply": {"step": "pending|network_creating|network_created|subnets_created|metadata_ip_set|dhcp_enabled|done|skipped|error", "error": null},
    "rollback": {"step": null}, "history": [...]
  } ] }
```

## 9. Hiển thị

| Bảng | Cột |
|---|---|
| Plan | `SRC PROJECT -> DST PROJECT | NETWORK | VLAN | ACTION | SUBNET | CIDR | DHCP | METADATA IP | WHY NOT FIRST IP` (match: `METADATA IP` = IP hiện tại + `(existing)`; dhcp disabled: `-`) |
| Preflight | `LEVEL | NETWORK | SUBNET | REASON` |
| Tiến trình | `[2/5] net=<name> vlan=2019  N1 network <dst uuid>  N2 subnet 10.0.0.0/24 <uuid>  N3 metadata 10.0.0.4  N4 dhcp enabled  N5 done (mtu 1500/1500)` |
| FAILED | như DESIGN-V2 §9.4: step, network/subnet, lý do, created list (id đích), not created, journal, continue/rollback |
| Cuối | lệnh kiểm tay NB/namespace (§7.5) |

## 10. CLI, exit code

`neutron-migrate net-sync [options]`

| Flag | Mặc định | Ý nghĩa |
|---|---|---|
| `--dry-run` / `-y` | bắt buộc 1 | |
| `--src-rc FILE`, `--dst-rc FILE` | nguồn: env `OS_*` nếu thiếu; **`--dst-rc` bắt buộc** | S5 |
| `--project…`, `--network…` (nguồn) | | |
| `--project-map FILE.yaml` | none | §3 |
| `--dst-physnet NAME` | `physnet1` | |
| `--metadata-skip-first N` | 3 | §7.2 (bắt đầu từ network+1+N) |
| `--exclude IP\|CIDR\|A-B` | ∅ | thêm vào occupied khi chọn IP metadata |
| `--copy-mtu` | off | §5.1 |
| `--journal-dir`, `--rollback JOURNAL`, `--no-resume` | như dhcp-move | |

Exit code: như DESIGN-V2 §10.

## 11. Credential (S5)

`rc.py` DESIGN-V2 §12 cho cả hai; hai `Connection` độc lập; P0 từ chối khi hai `OS_AUTH_URL` trùng; journal/log không password; `display.redact()` với bí mật của cả hai rc.

## 12. Unit test (`FakeCloud` ×2: nguồn OVS; đích OVN tự tạo metadata port `[]` khi `create_network`, tự thêm entry khi subnet `enable_dhcp=True` được tạo/bật mà chưa có)

| Test | Ref |
|---|---|
| `test_match_skip_when_vlan_and_cidrs_equal` · `test_match_error_vlan_same_cidr_differs` · `test_match_error_cidr_same_vlan_differs` · `test_match_flat_key` · `test_match_refuses_geneve_vxlan_multisegment` · `test_match_reports_existing_metadata_ip_and_warns` | S2, S9 |
| `test_project_map_name_default` · `test_project_map_file_overrides` · `test_project_map_missing_errors_with_hint` · `test_project_map_ambiguous_domain` | S3 |
| `test_attrs_network_copied_fields` · `test_attrs_mtu_not_copied_warn_on_diff` · `test_attrs_copy_mtu_flag` · `test_attrs_qos_warn_skip` · `test_attrs_subnet_copied_fields_gateway_null_sent_pools_unchanged` · `test_subnet_created_dhcp_disabled_first` | S1 |
| `test_ipv6_subnet_skipped_v6_only_network_skipped` | S7 |
| `test_metadata_ip_default_is_network_plus_4` · `test_metadata_ip_walks_up_over_source_dhcp_port_and_explains` (`.4` DHCP nguồn chưa dời → `.5`, `WHY NOT FIRST IP = 10.0.0.4: used by SOURCE port … (network:dhcp)`) · `test_metadata_ip_skips_source_aap_dest_port_gateway_exclude` · `test_metadata_ip_run_skip_uses_bisect` · `test_metadata_ip_none_errors` · `test_metadata_skip_first_param` · `test_metadata_dash_when_source_dhcp_disabled` | S6 |
| `test_metadata_step_order_c_subnet_nodhcp_then_pin_then_enable` · `test_metadata_pin_409_walks_up_once_then_fails` · `test_metadata_skip_when_no_distributed_port` · `test_enable_dhcp_does_not_change_pinned_ip` | §7.3-7.5 |
| `test_preflight_step1_not_done_warns_only` · `test_preflight_same_cloud_refused` · `test_dst_rc_required` · `test_preflight_pool_live_ips_warn` · `test_preflight_quota_warn` | P7, P0, S5, P13, P12 |
| `test_apply_writes_network_creating_before_call` · `test_resume_adopts_network_by_tag` · `test_resume_adopts_by_name_when_no_tag_and_empty` · `test_resume_continues_each_step` · `test_resume_errors_when_metadata_ip_already_different` · `test_resume_errors_when_dest_resource_deleted` | S4 |
| `test_tags_via_create_or_set_tags_fallback` | §1.1 |
| `test_rollback_refuses_when_vm_port_present` · `test_rollback_deletes_subnets_then_network_only_tool_created` · `test_rollback_skips_preexisting` | S4 |
| `test_plan_table_columns_full_uuid_metadata_column` · `test_failed_block_lists_created_dest_ids` · `test_journal_never_contains_passwords_two_clouds` | §9, §11 |

## 13. Kế hoạch lab

### 13.1 Đích OVN rẻ nhất

| Phương án | Chi phí | Nhận xét |
|---|---|---|
| **(A) CHỌN: VM `lab-ovnsync-1` kolla AIO OVN** trên cloud chính (flavor `cephha.compute` 8 vCPU/16 GB + volume 60 GB như `lab-ovsdhcp-*`), `neutron_plugin_agent=ovn`, `enable_distributed_floating_ip=yes` | 1 VM + 1 volume; kiểm quota trước: `openstack quota show admin -c ram -c instances -c cores` | mở rộng `Lab/ovs-dhcp-lab/01-outer-vms.sh` thêm node 3 |
| (B) Cloud OVN chính làm đích | 0 | **không ghi**; chỉ `--dry-run` để kiểm match/plan nếu user muốn |

### 13.2 Chung L2 VLAN giữa hai lab lồng nhau (**[SL] phải xác nhận**)

Trunk port trên cloud chính (CLI; Horizon có bug trunk):

```
# cloud chính (kolla-test .79), project admin
openstack network create lab-sync-trunk --disable-port-security
openstack subnet create lab-sync-trunk-sub --network lab-sync-trunk --subnet-range 192.0.2.0/24 --no-dhcp
for v in 100 101; do openstack network create lab-sync-vlan$v --disable-port-security; openstack subnet create lab-sync-vlan$v-sub --network lab-sync-vlan$v --subnet-range 10.$v.0.0/24 --no-dhcp; done
for h in lab-ovsdhcp-1 lab-ovsdhcp-2 lab-ovnsync-1; do
  openstack port create p-trunk-$h --network lab-sync-trunk --disable-port-security
  openstack network trunk create trunk-$h --parent-port p-trunk-$h
  for v in 100 101; do openstack port create p-$h-v$v --network lab-sync-vlan$v --disable-port-security --mac-address $(openstack port show p-trunk-$h -f value -c mac_address)
    openstack network trunk set trunk-$h --subport port=p-$h-v$v,segmentation-type=vlan,segmentation-id=$v; done
  openstack server add port $h p-trunk-$h; done
```

Trong mỗi nested VM: NIC mới làm `neutron_external_interface` (`globals.yml`), physnet1 → br-ex; `kolla-ansible reconfigure -t neutron` (nguồn) / deploy (đích). Fallback: network cloud chính `--vlan-transparent` (OVN `vlan-passthru`, `ovn_client.py:2151-2153`).

### 13.3 Test (ghi `LAB-TEST-NETSYNC.md`: lệnh nguyên văn + output)

`SRC=/etc/kolla/admin-openrc.sh` (lab-ovsdhcp-1); `DST=/root/dst-openrc.sh` (copy admin-openrc của lab-ovnsync-1).

| # | Mục tiêu | Lệnh / quan sát | Kỳ vọng |
|---|---|---|---|
| N0 | Chuẩn bị nguồn | `vlan100-net` (vlan 100), subnet `10.100.0.0/24` gw `.1` pool `.2-.200` dns `8.8.8.8` + host_route; project `proj-a` ở cả hai; **chưa** chạy dhcp-move (DHCP `.2/.3`); 1 VM nguồn `.4` với aap `.5`; 1 subnet v6 SLAAC | |
| N1 | Dry-run trước bước 1 | `neutron-migrate net-sync --src-rc $SRC --dst-rc $DST --network vlan100-net --dry-run` | WARN step-1 chưa chạy; `METADATA IP = 10.100.0.6`, `WHY NOT FIRST IP = 10.100.0.4: used by SOURCE port vm… (compute:nova)`; WARN v6 skip |
| N2 | Sau bước 1 + xóa VM `.4` | `dhcp-move … -y`; xóa VM; dry-run lại | `METADATA IP = 10.100.0.4`, `-` |
| N3 | Project mapping | đổi tên project đích → ERROR gợi ý; `map.yaml` `proj-a: proj-a-dst` → OK | |
| N4 | Apply | `… -y`; đích: `openstack network show vlan100-net -c provider:segmentation_id -c provider:physical_network -c mtu -c tags`; `openstack port list --network vlan100-net --device-owner network:distributed -c "Fixed IP Addresses"`; `openstack subnet show … -c allocation_pools -c enable_dhcp`; `docker exec ovn_northd ovn-nbctl find DHCP_Options cidr=10.100.0.0/24` | VLAN 100/physnet1; metadata `.4` duy nhất; pool `.2-.200` nguyên; `classless_static_route` chứa `169.254.169.254/32,10.100.0.4`, `server_id=10.100.0.1`; tag `netsync:src=<id>` |
| N5 | Idempotent | `--dry-run` lần 2 | tất cả `skip (match)`, cột METADATA IP `10.100.0.4 (existing)` |
| N6 | Match lỗi | tạo tay network vlan 101 với CIDR khác → `--network vlan101-net --dry-run` | ERROR; ngược lại CIDR khớp VLAN khác → ERROR |
| N7 | Crash + resume | kill ngay sau `N1 network`; chạy lại | `RESUMING`, adopt theo tag, N2-N5 |
| N8 | Race 409 | giữa `N2` và `N3` (dùng `--pause-debug 20`, cờ ẩn cho lab) tạo tay port `.4` trên đích | WARN replan → `.5`; dọn port, rollback, chạy lại |
| N9 | VM đích + metadata | boot VM đích `--fixed-ip .20`; compute đích `ip netns exec ovnmeta-<id> ip -br addr` → `.4`; VM `curl 169.254.169.254/latest/meta-data/`, `ip route` thấy `169.254.169.254 via 10.100.0.4`; từ VM nguồn `arping -D 10.100.0.4` | 1 MAC |
| N10 | Chung L2 | ping VM đích ↔ VM nguồn | thông |
| N11 | Rollback | boot VM đích rồi `--rollback <journal> -y` → từ chối; xóa VM → rollback xong (network/subnet/metadata port biến mất) | |
| N12 | Cred | thiếu `--dst-rc` → exit 2; rc hỏi mật khẩu không tty → exit 2; cùng auth_url → ERROR | |
| N13 | MTU | `global_physnet_mtu` khác ở đích → WARN; `--copy-mtu` vượt max → ERROR 400 | |
| N14 | Pre-existing khác quy tắc | tạo tay network/subnet đích vlan 102 với DHCP bật (metadata ngẫu nhiên) → dry-run | `skip (match)` + WARN metadata ≠ `.4`, không sửa |

## 14. Traceability

| QĐ | Mục | Unit test |
|---|---|---|
| S1 | §5 | `test_attrs_*`, `test_subnet_created_dhcp_disabled_first` |
| S2 | §4 | `test_match_*` |
| S3 | §3 | `test_project_map_*` |
| S4 | §8 | `test_apply_writes_network_creating_before_call`, `test_resume_*`, `test_rollback_*` |
| S5 | §11, DESIGN-V2 §12 | `test_dst_rc_required`, `test_preflight_same_cloud_refused`, `test_journal_never_contains_passwords_two_clouds` |
| S6 | §7 | `test_metadata_ip_*`, `test_metadata_skip_first_param`, `test_metadata_step_order_c_*`, `test_metadata_pin_409_walks_up_once_then_fails`, `test_enable_dhcp_does_not_change_pinned_ip`, `test_metadata_skip_when_no_distributed_port` |
| S7 | §5.2 | `test_ipv6_subnet_skipped_v6_only_network_skipped` |
| S8 | §6 P7 | `test_preflight_step1_not_done_warns_only` |
| S9 | §4 | `test_match_reports_existing_metadata_ip_and_warns` |
| §1.1 tags · §6 P12/P13 · §9 | | `test_tags_via_create_or_set_tags_fallback` · `test_preflight_quota_warn`, `test_preflight_pool_live_ips_warn` · `test_plan_table_columns_full_uuid_metadata_column`, `test_failed_block_lists_created_dest_ids` |

## 15. Điểm cần user phê duyệt

| # | Điểm | Đề xuất |
|---|---|---|
| A1 | `mtu` không copy (WARN lệch, `--copy-mtu` tùy chọn); `description` copy nguyên; marker ở `tags` | §5.1 |
| A2 | Subnet v6 skip; network chỉ v6 skip (S7) | |
| A3 | `--dst-rc` bắt buộc (không fallback env cho đích) | |
| A4 | Rollback từ chối khi có port ngoài `network:distributed`/`network:dhcp` | §8.3 |
| A5 | Lab đích = VM `lab-ovnsync-1` kolla AIO OVN + trunk subport (cần quota RAM; cách chung L2 phải xác nhận ở lab) | §13 |
| A6 | Pool đích copy nguyên; rủi ro IPAM đích cấp IP đang sống bên nguồn chỉ WARN (P13) — xử lý ở giai đoạn sau (§16) | |

## 16. Future / ngoài phạm vi

- IPAM hai chiều trên L2 chung: IP đích (metadata, VM đích) có thể bị IPAM nguồn cấp lại và ngược lại; hướng sau: tùy chọn thu hẹp pool đích/nguồn hoặc port giữ chỗ (lưu ý ARP responder OVN với port giữ chỗ **[SL]**).
- IPv6 (DESIGN-V2 §17; OVN bỏ DHCP_Options cho SLAAC `common/ovn/utils.py:584-588`).
- Security group / router / floating IP.
