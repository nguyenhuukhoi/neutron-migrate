# DESIGN — `net-sync` (đồng bộ network/subnet IPv4 từ cloud ML2/OVS sang cloud ML2/OVN cùng VLAN)

> Cập nhật 2026-12-03: `--include-ipv6` mở rộng thiết kế gốc IPv4-only bên dưới.
> Tự đọc/copy IPv6 address/RA modes và DHCP flag; IPv6 dùng allocation pool rỗng ở trạng thái cuối.
> Lab phát hiện POST pool rỗng sinh pool mặc định: tạo bằng một bootstrap IP trống, PUT để cấp IP
> metadata rồi PUT pool rỗng; journal cho phép resume giữa các bước. Stateful/static cần explicit
> fixed IP; SLAAC/stateless vẫn tự sinh IP và được cảnh báo
> trong plan. Match xét cả CIDR IPv6 khi bật cờ, từ chối mode mismatch; verify pool/modes/IP version;
> quota tính cả subnet IPv6. Cờ phải giữ nguyên khi resume, rollback dựa trên journal.
> Không copy router/RA source; cần kiểm tra data plane riêng. Chi tiết và ví dụ:
> [README — IPv6](README.md#ipv6-support-opt-in), test: `tests/test_ipv6.py`.
> Kết quả lab IPv6 thật: [LAB-TEST-IPV6-20261203.md](LAB-TEST-IPV6-20261203.md).

- Ngày: 2026-11-20 (bản 4: pool đích = **một địa chỉ** = IP metadata; mtu copy; bỏ mọi tương thích cũ) · Người thiết kế: Fable 5 (high) · Trạng thái: **thiết kế, chưa code**. Bước 1: [DESIGN-V2.md](DESIGN-V2.md). Cùng package `neutron_migrate/`.
- Nguồn = OpenStack 2026.1 kolla, ML2/OVS + neutron-dhcp-agent. Đích = OpenStack 2026.1 kolla, **ML2/OVN** (`enable_distributed_floating_ip=True`, `ovn_metadata_enabled=True`). Hai cloud **chung VLAN vật lý**, physnet `physnet1` ở cả hai. Cred admin cả hai. **Chỉ IPv4.**
- Nguồn trích dẫn: `neutron` stable/2026.1 (`6bdc1a4`), `nlib` 5.2.0, `sdk` 4.24.0. **[SRC]/[TN]/[SL]** như DESIGN-V2.
- Mục đích chung: bước 1 dời port DHCP-agent nguồn lên cuối subnet để **giải phóng IP thấp** trên L2 chung; bước 2 tạo network/subnet trên đích sao cho port `network:distributed` (metadata OVN) nhận IP thấp kế tiếp sau 3 IP đầu (thường `.4`) và IPAM đích **không thể** cấp IP nào khác.

## 0. Quyết định (user chốt, kể cả vòng duyệt 20/11)

| # | Quyết định | Mục |
|---|---|---|
| S1 | Chọn network nguồn theo `--project`/`--network`; tạo trên đích cùng **name**, `provider:network_type`, `provider:segmentation_id`, `provider:physical_network=physnet1`; subnet IPv4 copy CIDR, gateway_ip, dns_nameservers, host_routes, enable_dhcp; network copy `shared`, `router:external`, **`mtu`** | §5 |
| S2 | Đích đã có network khớp (**VLAN + CIDR**) → skip; VLAN khớp CIDR khác / CIDR khớp VLAN khác → ERROR preflight | §4 |
| S3 | Project đích = cùng **tên**; không có → ERROR yêu cầu mapping YAML `src: dst`; mapping ghi đè | §3 |
| S4 | Preflight; `--dry-run`/`-y`; journal + rerun tự tiếp + rollback thủ công (xóa chỉ thứ tool tạo, chỉ khi không có port ngoài port Neutron/OVN tự tạo) | §8 |
| S5 | Cred từ rc file `--src-rc`/`--dst-rc` (DESIGN-V2 §12); `--dst-rc` bắt buộc | §11 |
| S6 | **IP metadata đích** `X` = bắt đầu `network+1+N` (`--metadata-skip-first N`=3 → `.4`), đi lên tới IP đầu tiên đặt được (trong CIDR, ≠ gateway, ≠ broadcast, không dùng ở NGUỒN: fixed IP + allowed_address_pairs mọi port; không dùng ở ĐÍCH; không trong `--exclude`); ERROR chỉ khi hết IP; WARN nếu ≠ network+4 kèm `WHY NOT FIRST IP`; sorted + bisect | §7 |
| S7 | **Allocation pool đích = đúng một địa chỉ `[{start: X, end: X}]`** → OVN tự cấp `X` cho metadata port; IPAM đích không còn IP nào để tự cấp (VM migrate dùng fixed IP tường minh) → hết rủi ro trùng IP IPAM trên L2 chung. Pool nguồn **không dùng** cho việc gì khác ngoài hiển thị đối chiếu | §7 |
| S8 | Subnet IPv6 nguồn → skip + WARN; network chỉ v6 → skip + WARN | §5.2 |
| S9 | Bước 1 chưa chạy cho network → **WARN** (quy tắc S6 tự tránh IP DHCP nguồn) | §6 P7 |
| S10 | Network đích đã có (skip-match): chỉ **báo** IP metadata hiện tại, WARN nếu ≠ quy tắc S6; không sửa | §4 |
| S11 | Không giữ tương thích với script cũ: CLI mới `neutron-migrate net-sync`, không wrapper, không journal v1 | §10 |
| S12 | `mtu` copy luôn; đích từ chối (max physnet thấp hơn) → ERROR rõ ràng, không tạo gì | §5.1 |
| S13 | Rollback từ chối khi có port ngoài `network:distributed`/`network:dhcp`; description copy nguyên, marker ở tags; lab đích = VM `lab-ovnsync-1` kolla AIO OVN + trunk L2 | §8.3, §5.1, §13 |

## 1. Hành vi Neutron OVN / SDK làm nền (đã đối chiếu source)

### 1.1 Port metadata OVN, IPAM và DHCP native

| Sự kiện | Hành vi | Nguồn |
|---|---|---|
| `POST /networks` trên OVN | `create_network_postcommit` → `ovn_client.create_network`: logical switch + localnet port; rồi **`create_metadata_port`** (nếu `ovn_metadata_enabled`): `device_owner=network:distributed`, `device_id=ovnmeta-<net_id>`, fixed_ips `[]` (network mới chưa có subnet) | `plugins/ml2/drivers/ovn/mech_driver/mech_driver.py:736-748`; `ovsdb/ovn_client.py:2197-2215, 2879-2900`; `conf/plugins/ml2/drivers/ovn/ovn_conf.py:149, 412-413` |
| Chỉ **một** metadata port/network; `create_metadata_port` tái dùng port có sẵn; `ovn_db_sync` xóa port thừa | | `ovn_client.py:2859-2870, 2884-2886`; `ovsdb/ovn_db_sync.py:1061-1121` (1093-1100) |
| `POST /subnets` v4 `enable_dhcp=True` | `create_subnet_postcommit` → `ovn_client.create_subnet` → `update_metadata_port(subnet)`: subnet chưa có trong port → `plugin.update_port(fixed_ips += {subnet_id})` → **IPAM cấp từ allocation pool** | `mech_driver.py:810-813`; `ovn_client.py:2672-2680, 2902-2970` (2932-2938) |
| IPAM cấp tự động | duyệt từng pool, `av_set = pool − allocations`; pool 1 địa chỉ còn trống → `random.sample([X], 1)` = `X` (hoặc `prefer_next` → `X`); hết pool → `IpAddressGenerationFailure` | `ipam/drivers/neutrondb_ipam/driver.py:161-230` (173-178, 213-216) |
| Pool hợp lệ | mỗi range trong `[network+1, broadcast−1]`, không chồng; **gateway không được nằm trong pool** | `db/ipam_backend_mixin.py:296-330, 460-466` |
| Khi metadata port đổi/nhận fixed_ips | `update_port_postcommit` → `ovn_client.update_port`: LSP `addresses` + `external_ids[neutron:cidrs]`; **với metadata port, gọi `_update_subnet_dhcp_options` cho mọi subnet `enable_dhcp` mà port có IP** → DHCP_Options của subnet được (tạo/)tính lại với IP metadata hiện tại | `mech_driver.py:939-962, 1024`; `ovn_client.py:696-760` (737-751), `560-567`, `2626-2642` |
| Nội dung DHCPv4 options | `server_id = gateway_ip or metadata_port_ip` (server-id = **gateway**); `router = gateway`; `server_mac` ngẫu nhiên, giữ khi update; `classless_static_route = {169.254.169.254/32,<metadata_port_ip>, host_routes…, 0.0.0.0/0,gw}`; `dns_server`; `mtu` của network | `ovn_client.py:2492-2554` (2493-2498, 2506-2508, 2519-2523, 2531-2546); `2872-2877` |
| ovn-metadata-agent | `PortBindingUpdatedEvent._is_localport_ext_ids_update`: `neutron:cidrs` đổi → re-provision `ovnmeta-<net>`; namespace chỉ dựng trên chassis có VM của network | `agent/ovn/metadata/agent.py:153-175, 695-757` |
| `allowed_address_pairs` trùng IP metadata → 400 | | `mech_driver.py:651-703` |
| `create_subnet_postcommit` ném lỗi → ML2 **xóa subnet** vừa tạo | | `plugins/ml2/plugin.py:1493-1509` |
| MTU network | ML2 tính/kiểm theo `global_physnet_mtu`/`physical_network_mtus` đích; gửi `mtu` lớn hơn → 400 ở precommit (không tạo gì) | `plugins/ml2/plugin.py:1167`; `conf/plugins/ml2/config.py:53-61` |
| OVN type hỗ trợ `flat, vlan, geneve, vxlan, local`; `vlan_transparent` → `vlan-passthru` | | `mech_driver.py:614-619`; `ovn_client.py:2151-2153` |
| Xóa network: từ chối nếu còn port ngoài `AUTO_DELETE_PORT_OWNERS = [network:dhcp, network:distributed, network:floatingip_agent_gateway]`; port auto-delete xóa cùng. Xóa subnet: từ chối nếu còn allocation ngoài nhóm đó | | `db/db_base_plugin_v2.py:569-592, 1135-1137`; `common/_constants.py:85-87` |
| Tags khi tạo: ext `tag-creation`; không có → `PUT /…/tags` sau | | nlib `api/definitions/tag_creation.py:23`; sdk `_proxy.py:1574-1600, 7907` |

### 1.2 SDK (ngoài DESIGN-V2 §1.4)

| Gọi | Nguồn (sdk) |
|---|---|
| `create_network(name=, provider_network_type=, provider_physical_network=, provider_segmentation_id=, is_shared=, is_router_external=, is_port_security_enabled=, mtu=, description=, is_vlan_transparent=, project_id=, tags=)` | `_proxy.py:3160-3170`; `network.py:30-48, 62-122` |
| `create_subnet(network_id=, ip_version=4, cidr=, gateway_ip=None|str, allocation_pools=[{'start': X, 'end': X}], dns_nameservers=, host_routes=, is_dhcp_enabled=, service_types=, description=, project_id=)` — `gateway_ip=None` gửi `null` **[TN venv]** | `_proxy.py:7597-7607`; `subnet.py:54-96` |
| `delete_subnet(subnet, ignore_missing=False)` · `delete_network(network, ignore_missing=False)` | `_proxy.py:7608-7635, 3171-3185` |
| `ports(network_id=, device_owner='network:distributed')` · `set_tags(resource, tags)` · `find_extension('tag-creation')` · `agents(agent_type='OVN Controller agent')` | `_proxy.py:4154, 7907, 1574, 598` |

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

## 4. Khớp network đích (S2, S10)

Khóa VLAN = `(network_type, physical_network, segmentation_id)`; `flat` → `(flat, physnet1)`. CIDR chuẩn hóa `ipaddress.ip_network(strict=False)`.

| Đích | Kết quả |
|---|---|
| Không network cùng khóa, không subnet trùng CIDR trên physnet1 | **CREATE** |
| Network cùng khóa, tập CIDR v4 == nguồn (sau khi bỏ v6) | **SKIP (match)**; tên khác → WARN; **báo IP metadata hiện tại** mỗi subnet + pool hiện tại, WARN nếu IP ≠ quy tắc S6 hoặc pool ≠ `[X,X]` (không sửa) |
| Cùng khóa, tập CIDR khác | **ERROR** `vlan <id> exists on dest as <name> (<id>) with CIDRs […]; source has […]` — trừ network do **journal hiện tại** tạo (resume) |
| Subnet cùng CIDR ở network khác khóa | **ERROR** `cidr … exists on dest in <name> (vlan X) but source vlan is Y` |
| Nguồn > 1 segment, type ∉ {vlan, flat}, vlan không có segmentation_id | **ERROR** |

## 5. Thuộc tính copy

### 5.1 Network

| Thuộc tính | Quyết định | Lý do |
|---|---|---|
| `name`, `provider:network_type`, `provider:segmentation_id`, `shared`, `router:external`, `admin_state_up`, **`mtu`** | copy; `provider:physical_network` = `--dst-physnet` (mặc định `physnet1`) | S1, S12 |
| `mtu` bị đích từ chối (400, max physnet đích thấp hơn) | ERROR `dest rejected mtu <n> for physnet1: <msg>; raise physical_network_mtus on dest`; 400 xảy ra ở precommit nên không có gì được tạo (`plugin.py:1167`) | S12; API không lộ max MTU đích → không preflight được, nhưng heuristic: nếu đích đã có network vlan trên physnet1 với `mtu` < mtu nguồn → WARN trước |
| `port_security_enabled` | copy | mặc định cho port mới |
| `description` | copy nguyên | marker ở tags |
| `tags` | copy + thêm `netsync:src=<src net id>` | khóa adopt khi resume, bằng chứng "do tool tạo" khi rollback |
| `vlan_transparent` | copy nếu True; đích thiếu ext → ERROR | `ovn_client.py:2151-2153` |
| `dns_domain` | copy nếu non-empty và đích có `dns-domain-ports`; không thì WARN | |
| `availability_zone_hints`, `is_default`, `qos_policy_id` | không copy (qos → WARN) | |

### 5.2 Subnet (IPv4)

| Thuộc tính | Quyết định |
|---|---|
| `name`, `cidr`, `ip_version=4`, `gateway_ip` (kể cả `null`), `dns_nameservers`, `host_routes`, `service_types`, `description`, `enable_dhcp` (**copy thẳng**), tags (+`netsync:src=<src subnet id>`) | copy |
| `allocation_pools` | **`[{start: X, end: X}]`** với `X` = IP metadata (§7) — kể cả khi nguồn `enable_dhcp=False` (để sau này bật DHCP tay vẫn ra `X`). Pool nguồn chỉ hiện ở cột `SRC POOLS` để đối chiếu, không dùng |
| `subnetpool_id` → không copy (WARN); `segment_id` ≠ null → ERROR (routed) | |
| IPv6 | skip + WARN (S8) |

## 6. Preflight (ERROR → exit 3, chưa ghi gì)

| # | Kiểm | Mức |
|---|---|---|
| P0 | Nạp 2 rc; `OS_AUTH_URL` nguồn == đích → ERROR | ERROR |
| P1 | Admin cả hai (`agents()` 403 → ERROR) | ERROR |
| P2 | Đích là OVN (agent `OVN Controller agent`); không → WARN "no network:distributed port expected; verify step will only check pool" | WARN |
| P3 | Selection nguồn (DESIGN-V2 F2-F4) | ERROR |
| P4 | Network nguồn: type ∈ {vlan, flat}, 1 segment; physnet nguồn ≠ physnet1 → WARN | ERROR/WARN |
| P5 | Khớp đích (§4) | ERROR |
| P6 | Project mapping (§3) | ERROR |
| P7 | Bước 1: port `network:dhcp` nguồn trên subnet v4 không ở IP ≥ `last_usable − 8` → WARN "source DHCP ports not relocated (run dhcp-move first)" | WARN |
| P8 | `X` tính được (§7.2) cho mọi subnet v4; không có → ERROR; ≠ network+1+N → WARN + `WHY NOT FIRST IP`; `X` == gateway không thể xảy ra (gateway bị loại) | ERROR/WARN |
| P9 | Ext đích: `provider`, `tag-creation` (không có → `set_tags`), `vlan-transparent`/`dns-domain-ports` nếu cần | ERROR/WARN |
| P10 | Journal dở cùng selection → resume; khác selection cùng network nguồn → ERROR | ERROR |
| P11 | Subnet v6 → WARN skip; network chỉ v6 → WARN skip | WARN |
| P12 | Quota đích theo project đã map: `used + reserved + số cần tạo ≤ limit`; không đọc được quota hoặc dữ liệu không hợp lệ cũng chặn; limit âm là unlimited, thiếu `reserved` tính 0 | ERROR (exit 3, trước khi tạo tài nguyên) |
| P13 | MTU heuristic (§5.1) | WARN |

## 7. IP port metadata OVN trên đích (S6, S7)

### 7.1 Vì sao đặt tường minh

`ovnmeta-<net>` trên mỗi compute đích mang IP metadata và trả lời ARP trên L2 chung. Để OVN tự chọn = IPAM bốc ngẫu nhiên trong pool copy từ nguồn → có thể trùng IP VM nguồn. DHCP native OVN dùng `server_id = gateway` (`ovn_client.py:2498`) nên chỉ metadata port chiếm IP. Pool một địa chỉ (S7) vừa ép IP metadata = `X`, vừa chặn IPAM đích cấp bất kỳ IP nào khác.

### 7.2 Chọn `X` (walk-up)

```
occupied_union[subnet] = fixed IPs + aap (IP/CIDR) mọi port NGUỒN trên network nguồn
                       ∪ fixed IPs + aap mọi port ĐÍCH trên network đích (nếu có — resume/match)
                       ∪ {gateway_ip} ∪ --exclude                                     # ipplan.build_occupied(cloud=src|dst)
runs = merge_runs(occupied_union)                                                   # sorted (lo,hi)
c = network_address + 1 + N          # N = --metadata-skip-first (3) → .4
while c <= last_usable(net):         # v4: broadcast-1
    i = bisect(runs, c); if c not in runs[i]: return c
    c = runs[i].hi + 1
return None → ERROR "no assignable address for metadata port in <cidr>"
```

`why_not_first` (cột `WHY NOT FIRST IP`, chỉ giải thích `network+1+N`): `-` khi chọn đúng; `10.0.0.4: used by SOURCE port <name|uuid> (network:dhcp)` · `… used by DEST port …` · `… allowed_address_pair of SOURCE port …` · `… gateway` · `… excluded by --exclude`. `ipplan.pick_up` là hàm mới cạnh `pick` (walk-down của dhcp-move).

### 7.3 Cách ghim — so sánh và chọn

| Phương án | Cơ chế | Nhận xét |
|---|---|---|
| **(e) CHỌN: `create_subnet(allocation_pools=[{X,X}], enable_dhcp=<nguồn>)`** | `enable_dhcp=True`: `create_subnet` → `update_metadata_port` → `update_port(fixed_ips += {subnet_id})` → IPAM chỉ còn `X` (`driver.py:173-178, 213-216`) → metadata port = `X`; `ovn_client.update_port` của metadata port tính DHCP_Options với `X` (737-751, 2872-2877). `enable_dhcp=False`: không cấp gì; bật DHCP sau cũng ra `X`. Gateway ∉ pool được bảo đảm vì `X ≠ gateway` (`ipam_backend_mixin.py:460-466`) | **1 lệnh/subnet**, không bước ghim riêng, không IP thừa; IPAM đích không thể cấp IP khác (cũng là S7) |
| (a) tạo subnet pool nguồn → `update_port` về `X` | hoạt động (DHCP_Options được tính lại nhờ 737-751) nhưng cấp 1 IP ngẫu nhiên trước (có thể đang sống bên nguồn) và pool không phải `[X,X]` | loại |
| (b) tạo trước port `network:distributed` | metadata port đã tồn tại ngay sau `create_network` (2214); port thứ 2 bị db_sync xóa | loại |
| (c) subnet `enable_dhcp=False` → ghim port → bật DHCP | đúng nhưng 3 bước; thừa khi đã có (e) | loại |

### 7.4 Race

| Cửa sổ | Phân tích |
|---|---|
| Giữa `create_subnet` và việc IPAM cấp `X` cho metadata port | cùng một request `POST /subnets` (postcommit) → không có cửa sổ API. Port tay của user tạo **sau** đó mà không chỉ IP → `IpAddressGenerationFailure` (pool cạn) — đúng ý S7 |
| Port tay chiếm `X` **trước** khi tool tạo subnet (giữa dry-run và `-y`) | không thể trên network mới (chưa có subnet); trên network đích đã có (match) tool không tạo gì |
| `create_subnet_postcommit` lỗi (vd metadata port không cấp được) | ML2 xóa subnet (`plugin.py:1493-1509`) → tool thấy subnet không tồn tại → FAILED rõ ràng, journal `subnet_creating` |
| Bên nguồn cấp `X` sau này cho VM nguồn (X trong pool nguồn) | ngoài phạm vi; P7/dry-run đã cảnh báo; `X` chọn tránh mọi IP nguồn đang dùng tại thời điểm chạy |

### 7.5 Verify sau tạo

API: subnet `allocation_pools == [{X,X}]`, `enable_dhcp == nguồn`; nếu `enable_dhcp=True`: metadata port tồn tại, `fixed_ips` có **đúng một** entry cho subnet và `ip_address == X`; không có port `network:distributed` thứ 2. Sai → FAILED (không tự sửa). Lệnh kiểm tay in cuối: `docker exec ovn_northd ovn-nbctl --no-leader-only find DHCP_Options external_ids:subnet_id=<dst subnet>` (kỳ vọng `classless_static_route` chứa `169.254.169.254/32,X`, `server_id=<gateway>`); khi có VM: `ip netns exec ovnmeta-<dst net> ip -br addr`. Đích không có metadata port (ovn_metadata tắt) → WARN, chỉ verify pool.

## 8. Thứ tự bước, journal, resume, rollback

### 8.1 Bước (apply, trên đích)

| Bước | Hành động | Ghi journal | Kiểm sau |
|---|---|---|---|
| N0 `pending` | — | — | — |
| N1 `network_created` | `create_network(... mtu=, tags=[…,'netsync:src=<src id>'])` (không `tag-creation` → `set_tags` ngay) | `step=network_creating` **trước** khi gọi; xong `dst_network_id` | re-get; `metadata_port_id` (nếu có) |
| N2 `subnets_created` | mỗi subnet v4: re-inventory occupied, tính lại `X` (≠ plan → WARN), `create_subnet(allocation_pools=[{X,X}], is_dhcp_enabled=<nguồn>, …)` | per-subnet `step=subnet_creating` trước, `dst_subnet_id` + `metadata_ip=X` sau | re-get subnet; metadata port fixed_ips chứa `(subnet, X)` nếu DHCP bật |
| N3 `done` | verify §7.5; so `mtu` đích == nguồn | `step=done` | |
| `skipped` | match §4 | ghi IP metadata/pool hiện tại + WARN | |
| `error` | | journal `apply_incomplete`, exit 4 | |

409 khi `create_subnet` (CIDR chồng vừa xuất hiện) → ERROR, không replan.

### 8.2 Reconcile khi rerun

Selection chuẩn hóa = {src auth_url+project, dst auth_url+project, src network IDs, sha256(project-map), `--metadata-skip-first`, `--exclude`}.

| Journal step | Quan sát đích | Hành động |
|---|---|---|
| `network_creating` | network cùng khóa VLAN có tag `netsync:src=<src id>` → adopt; không tag nhưng `name == src` ∧ 0 subnet ∧ `created_at ≥ journal.created_at` → adopt + WARN; khác → ERROR | tránh tạo đôi |
| `network_created` / `subnet_creating` | subnet cùng CIDR đã có trên network ta → adopt (kiểm pool `[X,X]`, khác → ERROR); chưa có → N2 | |
| `subnets_created` | | N3 |
| bất kỳ | resource theo id **không còn** | ERROR "dest resource deleted outside tool" |

### 8.3 Rollback (`--rollback JOURNAL -y`, ngược thứ tự)

| Bước | Điều kiện | Hành động |
|---|---|---|
| R1 | network theo `dst_network_id` **và** tag `netsync:src=<src id>` | port trên network chỉ được ∈ `{network:distributed, network:dhcp}` (`_constants.py:85-87`); có port khác → **từ chối** `network in use: <n> ports (<owners>)`, exit 5 |
| R2 | | `delete_subnet` từng `dst_subnet_id` (`db_base_plugin_v2.py:1135-1137`) |
| R3 | | `delete_network` — metadata port auto-delete (`db_base_plugin_v2.py:569-592`) |
| | network `skipped` (pre-existing) | `SKIP (pre-existing)` |

### 8.4 Journal schema

```json
{ "schema": 2, "tool": "net-sync", "transaction_id": "...", "status": "...", "created_at": "...",
  "src": {"auth_url": "...", "project_name": "..."}, "dst": {"auth_url": "...", "project_name": "..."},
  "selection": {"project_ids": [...], "network_ids": [...], "project_map_sha256": "...", "metadata_skip_first": 3, "exclude": [...]},
  "project_map_resolved": {"<src pid>": "<dst pid>"},
  "networks": [ {
    "src": {"id": "...", "name": "...", "project_id": "...", "vlan": 2019, "type": "vlan", "physnet": "physnet1", "mtu": 1500},
    "dst": {"id": null, "project_id": "...", "name": "...", "metadata_port_id": null},
    "subnets": [ {"src_id": "...", "cidr": "10.0.0.0/24", "gateway_ip": "10.0.0.1", "enable_dhcp": true, "pools_src": [{"start": "10.0.0.2", "end": "10.0.0.200"}],
                  "metadata_ip": "10.0.0.4", "why_not_first": "-", "dst_id": null, "metadata_ip_actual": null,
                  "step": "pending|subnet_creating|created"} ],
    "apply": {"step": "pending|network_creating|network_created|subnets_created|done|skipped|error", "error": null},
    "rollback": {"step": null}, "history": [...]
  } ] }
```

## 9. Hiển thị

| Bảng | Cột |
|---|---|
| Plan | `SRC PROJECT -> DST PROJECT | NETWORK | VLAN | MTU | ACTION | SUBNET | CIDR | DHCP | SRC POOLS | DST POOL | METADATA IP | WHY NOT FIRST IP` (match: `METADATA IP` = IP hiện tại + `(existing)`, `DST POOL` = pool hiện tại) |
| Preflight | `LEVEL | NETWORK | SUBNET | REASON` |
| Tiến trình | `[2/5] net=<name> vlan=2019 mtu=1500  N1 network <dst uuid>  N2 subnet 10.0.0.0/24 <uuid> pool [10.0.0.4] metadata 10.0.0.4 OK  N3 done` |
| FAILED | như DESIGN-V2 §9.4: step, network/subnet, lý do, created list (id đích), not created, journal, continue/rollback |
| Cuối | lệnh kiểm tay NB/namespace (§7.5) |

## 10. CLI, exit code (S11: chỉ CLI mới)

`neutron-migrate net-sync [options]`

| Flag | Mặc định | Ý nghĩa |
|---|---|---|
| `--dry-run` / `-y` | bắt buộc 1 | |
| `--src-rc FILE`, `--dst-rc FILE` | nguồn: env `OS_*` nếu thiếu; **`--dst-rc` bắt buộc** | S5 |
| `--project…`, `--network…` (nguồn) | | |
| `--project-map FILE.yaml` | none | §3 |
| `--dst-physnet NAME` | `physnet1` | |
| `--metadata-skip-first N` | 3 | §7.2 |
| `--exclude IP\|CIDR\|A-B` | ∅ | thêm vào occupied |
| `--journal-dir`, `--rollback JOURNAL` | như dhcp-move | (`--no-resume` đã bỏ, §17) |

Exit code: như DESIGN-V2 §10.

## 11. Credential (S5)

`rc.py` DESIGN-V2 §12 cho cả hai; hai `Connection` độc lập; P0 từ chối khi hai `OS_AUTH_URL` trùng; journal/log không password; `display.redact()` với bí mật của cả hai rc.

## 12. Unit test (`FakeCloud` ×2: nguồn OVS; đích OVN tự tạo metadata port `[]` khi `create_network`, tự cấp IP từ pool khi subnet `enable_dhcp=True`, `IpAddressGenerationFailure` khi pool cạn)

| Test | Ref |
|---|---|
| `test_match_skip_when_vlan_and_cidrs_equal` · `test_match_error_vlan_same_cidr_differs` · `test_match_error_cidr_same_vlan_differs` · `test_match_flat_key` · `test_match_refuses_geneve_vxlan_multisegment` · `test_match_reports_existing_metadata_ip_and_pool_warns` | S2, S10 |
| `test_project_map_name_default` · `test_project_map_file_overrides` · `test_project_map_missing_errors_with_hint` · `test_project_map_ambiguous_domain` | S3 |
| `test_attrs_network_copied_fields_incl_mtu` · `test_attrs_mtu_rejected_is_clear_error_nothing_created` · `test_attrs_mtu_heuristic_warn` · `test_attrs_qos_warn_skip` · `test_attrs_subnet_copied_fields_gateway_null_sent` · `test_subnet_pool_is_single_metadata_ip_even_when_dhcp_disabled` | S1, S7, S12 |
| `test_ipv6_subnet_skipped_v6_only_network_skipped` | S8 |
| `test_metadata_ip_default_is_network_plus_4` · `test_metadata_ip_walks_up_over_source_dhcp_port_and_explains` · `test_metadata_ip_skips_source_aap_dest_port_gateway_exclude` · `test_metadata_ip_run_skip_uses_bisect` · `test_metadata_ip_none_errors` · `test_metadata_skip_first_param` | S6 |
| `test_create_subnet_single_pool_yields_metadata_ip` · `test_verify_fails_when_metadata_ip_differs` · `test_verify_pool_only_when_no_distributed_port` · `test_dest_cannot_autoallocate_after_metadata` | §7.3-7.5 |
| `test_preflight_step1_not_done_warns_only` · `test_preflight_same_cloud_refused` · `test_dst_rc_required` · `test_preflight_quota_blocks_without_writes` · `test_preflight_quota_unreadable_blocks` · `test_preflight_quota_incomplete_blocks` · `test_preflight_quota_unlimited_or_exact_capacity` | S9, P0, S5, P12 |
| `test_apply_writes_network_creating_before_call` · `test_resume_adopts_network_by_tag` · `test_resume_adopts_by_name_when_no_tag_and_empty` · `test_resume_adopts_subnet_by_cidr_checks_pool` · `test_resume_errors_when_dest_resource_deleted` | S4 |
| `test_tags_via_create_or_set_tags_fallback` | §1.1 |
| `test_rollback_refuses_when_vm_port_present` · `test_rollback_deletes_subnets_then_network_only_tool_created` · `test_rollback_skips_preexisting` | S4, S13 |
| `test_plan_table_columns_full_uuid` · `test_failed_block_lists_created_dest_ids` · `test_journal_never_contains_passwords_two_clouds` | §9, §11 |

## 13. Kế hoạch lab

### 13.1 Đích OVN (S13, đã duyệt)

VM `lab-ovnsync-1` kolla AIO OVN trên cloud chính (flavor `cephha.compute` 8 vCPU/16 GB + volume 60 GB như `lab-ovsdhcp-*`), `neutron_plugin_agent=ovn`, `enable_distributed_floating_ip=yes`; kiểm quota trước: `openstack quota show admin -c ram -c instances -c cores`. Mở rộng `Lab/ovs-dhcp-lab/01-outer-vms.sh` thêm node 3. Không ghi vào cloud OVN chính.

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

Trong mỗi nested VM: NIC mới làm `neutron_external_interface` (`globals.yml`), physnet1 → br-ex; `kolla-ansible reconfigure -t neutron` (nguồn) / deploy (đích). Fallback: network cloud chính `--vlan-transparent` (`ovn_client.py:2151-2153`).

### 13.3 Test (ghi `LAB-TEST-NETSYNC.md`: lệnh nguyên văn + output)

`SRC=/etc/kolla/admin-openrc.sh` (lab-ovsdhcp-1); `DST=/root/dst-openrc.sh` (copy admin-openrc của lab-ovnsync-1).

| # | Mục tiêu | Lệnh / quan sát | Kỳ vọng |
|---|---|---|---|
| N0 | Chuẩn bị nguồn | `vlan100-net` (vlan 100), subnet `10.100.0.0/24` gw `.1` pool `.2-.200` dns `8.8.8.8` + host_route; project `proj-a` ở cả hai; **chưa** chạy dhcp-move (DHCP `.2/.3`); VM nguồn `.4` aap `.5`; subnet v6 SLAAC | |
| N1 | Dry-run trước bước 1 | `neutron-migrate net-sync --src-rc $SRC --dst-rc $DST --network vlan100-net --dry-run` | WARN step-1; `METADATA IP = 10.100.0.6`, `WHY NOT FIRST IP = 10.100.0.4: used by SOURCE port vm… (compute:nova)`; `DST POOL = [10.100.0.6]`; WARN v6 |
| N2 | Sau bước 1 + xóa VM `.4` | `dhcp-move … -y`; xóa VM; dry-run lại | `METADATA IP = 10.100.0.4`, `-`, `DST POOL = [10.100.0.4]` |
| N3 | Project mapping | đổi tên project đích → ERROR gợi ý; `map.yaml` `proj-a: proj-a-dst` → OK | |
| N4 | Apply | `… -y`; đích: `openstack network show vlan100-net -c provider:segmentation_id -c provider:physical_network -c mtu -c tags`; `openstack subnet show … -c allocation_pools -c enable_dhcp -c gateway_ip -c dns_nameservers -c host_routes`; `openstack port list --network vlan100-net --device-owner network:distributed -c "Fixed IP Addresses"`; `docker exec ovn_northd ovn-nbctl find DHCP_Options cidr=10.100.0.0/24` | VLAN 100/physnet1, mtu = nguồn; pool `10.100.0.4-10.100.0.4`; metadata `.4` duy nhất; `classless_static_route` chứa `169.254.169.254/32,10.100.0.4`, `server_id=10.100.0.1`; tag `netsync:src=<id>` |
| N5 | IPAM đích cạn | `openstack port create --network vlan100-net p-auto` (không fixed-ip) | lỗi `No more IP addresses available`; `--fixed-ip ip-address=10.100.0.20` → OK |
| N6 | Idempotent | `--dry-run` lần 2 | `skip (match)`, `10.100.0.4 (existing)` |
| N7 | Match lỗi | tạo tay network vlan 101 CIDR khác → `--network vlan101-net --dry-run` | ERROR; ngược lại CIDR khớp VLAN khác → ERROR |
| N8 | Crash + resume | kill ngay sau `N1 network`; chạy lại | `RESUMING`, adopt theo tag, N2-N3 |
| N9 | VM đích + metadata | boot VM đích `--fixed-ip .20`; compute đích `ip netns exec ovnmeta-<id> ip -br addr` → `.4`; VM `curl 169.254.169.254/latest/meta-data/`, `ip route` thấy `169.254.169.254 via 10.100.0.4`; từ VM nguồn `arping -D 10.100.0.4` | 1 MAC |
| N10 | Chung L2 | ping VM đích ↔ VM nguồn | thông |
| N11 | Rollback | boot VM đích rồi `--rollback <journal> -y` → từ chối; xóa VM → rollback xong | |
| N12 | Cred | thiếu `--dst-rc` → exit 2; rc hỏi mật khẩu không tty → exit 2; cùng auth_url → ERROR | |
| N13 | MTU | đặt `physical_network_mtus=physnet1:1400` ở đích → apply | ERROR rõ "dest rejected mtu 1500", không tạo gì; dry-run WARN heuristic nếu đích có network vlan mtu 1400 |
| N14 | Pre-existing khác quy tắc | tạo tay network/subnet đích vlan 102 với pool rộng, DHCP bật → dry-run | `skip (match)` + WARN metadata ≠ `.4` / pool ≠ `[X,X]`, không sửa |
| N15 | Nguồn `enable_dhcp=False` | subnet nguồn tắt DHCP → apply | đích subnet DHCP tắt, pool `[X,X]`, metadata port không có IP trên subnet; `openstack subnet set --dhcp` tay → metadata nhận `X` |

## 14. Traceability

| QĐ | Mục | Unit test |
|---|---|---|
| S1, S12 | §5 | `test_attrs_*`, `test_subnet_pool_is_single_metadata_ip_even_when_dhcp_disabled` |
| S2 | §4 | `test_match_*` |
| S3 | §3 | `test_project_map_*` |
| S4 | §8 | `test_apply_writes_network_creating_before_call`, `test_resume_*`, `test_rollback_*` |
| S5 | §11 | `test_dst_rc_required`, `test_preflight_same_cloud_refused`, `test_journal_never_contains_passwords_two_clouds` |
| S6 | §7.2 | `test_metadata_ip_*`, `test_metadata_skip_first_param` |
| S7 | §7.3-7.5 | `test_create_subnet_single_pool_yields_metadata_ip`, `test_verify_fails_when_metadata_ip_differs`, `test_verify_pool_only_when_no_distributed_port`, `test_dest_cannot_autoallocate_after_metadata` |
| S8 / S9 / S10 | §5.2 / §6 P7 / §4 | `test_ipv6_subnet_skipped_v6_only_network_skipped` / `test_preflight_step1_not_done_warns_only` / `test_match_reports_existing_metadata_ip_and_pool_warns` |
| S13 | §8.3, §5.1 | `test_rollback_refuses_when_vm_port_present`, `test_attrs_network_copied_fields_incl_mtu` |
| §1.1 tags · P12 · §9 | | `test_tags_via_create_or_set_tags_fallback` · `test_preflight_quota_blocks_without_writes` · `test_plan_table_columns_full_uuid`, `test_failed_block_lists_created_dest_ids` |

## 15. Trạng thái phê duyệt (20/11)

| # | Điểm | Kết luận |
|---|---|---|
| A1 | mtu | **copy luôn**, lỗi đích → ERROR rõ (S12); description copy nguyên, marker ở tags |
| A2 | v6 skip | đã duyệt (S8) |
| A3 | `--dst-rc` bắt buộc | đã duyệt (S5) |
| A4 | rollback từ chối khi có port ngoài auto-created | đã duyệt (S13) |
| A5 | lab `lab-ovnsync-1` + trunk L2 | đã duyệt (S13); cách chung L2 vẫn [SL] |
| A6 | pool đích | **thay bằng S7**: pool = `[X,X]` |

## 17. Thay đổi sau code review (2026-11-20, user chốt)

| # | Thay đổi | Thay cho |
|---|---|---|
| R1 (1B) | AAP có CIDR chứa trọn subnet (port NGUỒN **hoặc** ĐÍCH trong tập occupied của IP metadata) → preflight **ERROR** exit 3 với thông điệp như DESIGN-V2 §18 R1 | §7.2 |
| R2 (2A) | Rerun tiếp journal dở khi mọi network nguồn của journal nằm trong selection và cùng cloud nguồn + đích (auth_url + project cred), cùng `--exclude`; tool cũng đòi cùng `--metadata-skip-first`, `--dst-physnet`, sha256 project-map (đổi chúng là đổi thứ sẽ tạo). Network mới → INFO, để lần sau; không phủ → ERROR xung đột kèm path | §8.2 |
| R3 | Bỏ `--no-resume` | §10 |
| R4 (F3) | Rollback bị từ chối (network đích có port lạ) → exit 3, status journal **không đổi**, kiểm cho mọi network trước khi xóa gì; `rollback_incomplete` (exit 5) chỉ khi đã xóa một phần | §8.3 R1 "exit 5" |
| R5 (F5) | Adopt-by-name khi resume chấp nhận `created_at` đích sớm hơn journal tối đa 120 s (lệch đồng hồ); không adopt được → lỗi kèm gợi ý `openstack network set --tag netsync:src=<id> <net>` hoặc xóa network | §8.2 |
| R6 (F11) | WARN khi host_route copy có nexthop = fixed IP của port `network:dhcp` / `network:router_*` nguồn | §5.2 |
| R7 (lab) | P2: đích là OVN nếu có agent sống loại `OVN Controller agent` **hoặc** `OVN Controller Gateway agent` (kolla AIO chỉ báo loại sau); thêm WARN riêng khi không có `OVN Metadata agent` / `OVN Neutron agent` | §6 P2 |
| R8 (lab BUG-NS1) | **Không bao giờ gửi `tags` trong POST**: kolla 2026.1 (Neutron 28.0.3) liệt kê `tag-creation` nhưng trả 400 `Attribute 'tags' not allowed in POST`. Luôn tạo trơn rồi `set_tags` ngay; crash giữa hai bước → resume adopt-by-name (network) / adopt-by-CIDR + gắn tag (subnet); rollback gặp network chưa tag → từ chối kèm gợi ý (exit 3) | §1.1 dòng Tags, §5.1, §6 P9, §8.1 N1 |
| R9 (lab OBS-NS3) | Đích từ chối create đầu tiên (400, vd MTU) khi journal chưa tạo gì → ERROR exit 3, journal `aborted` (không resume, không chặn); đã tạo network khác trong journal → giữ exit 4 | §5.1 S12, §8.1 |
| R10 | Mọi 403 trước apply → ERROR exit 3 `admin credentials required` (lab BUG-DM1, áp dụng cả net-sync); rollback journal kẹt `network_creating` chỉ nhận network có tag **và** `created_at` quanh bước `network_creating` của chính nó | §6 P1, §8.3 |
| R11 (lab OBS-NS6, rerun 25/11) | P1: danh sách agent **rỗng** ở nguồn hoặc đích (member: policy lọc) → ERROR exit 3 `admin credentials required on the <source/dest> cloud`; P2 dùng lại danh sách đã qua P1 nên không còn WARN giả "no alive OVN Controller agent" | §6 P1, P2 |
| R12 (lab OBS-NS5) | Network nguồn có cả 3 thuộc tính `provider:*` = null (member không thấy) → ERROR `admin credentials required on the source cloud (provider attributes hidden by policy)` thay vì "type None not supported" | §6 P4 |
| R13 (lab OBS-NS7) | WARN mỗi subnet nguồn (network sẽ tạo) không có `dns_nameservers`: nguồn VM dùng IP port DHCP làm DNS, đích OVN phát mặc định (`[ovn] dns_servers` hoặc resolv.conf của neutron-server, lab: `127.0.0.53`); khuyên đặt `dns_nameservers` ở nguồn trước khi sync hoặc cấu hình `[ovn] dns_servers` ở đích. Hiện cả ở dry-run | §6, §5.2 |

## 16. Future / ngoài phạm vi

- Trả pool đích về dải thật khi cutover xong (hiện tool không làm).
- IPv6 (DESIGN-V2 §17; OVN bỏ DHCP_Options cho SLAAC `common/ovn/utils.py:584-588`).
- Security group / router / floating IP.
