# DESIGN v2 — `dhcp-move` (dời IP port DHCP Neutron về cuối subnet + ép dhcp-agent dựng lại)

> Cập nhật 2026-12-03: đã thêm `--include-ipv6`; phần IPv4-only/IPv6 future bên dưới là
> thiết kế gốc. Mặc định vẫn bỏ qua IPv6. Khi bật cờ, tự detect mode: dời IPv6 stateful,
> giữ SLAAC/stateless và subnet tắt DHCP; DHCP bật nhưng mode không rõ hoặc RA không nhất quán
> thì ERROR. IPv6 dùng địa chỉ cuối prefix (không có broadcast), bỏ /128, tránh fixed IP/AAP/exclude
> theo đúng address family. Cờ được lưu trong selection để kiểm tra resume; rollback đọc journal.
> Xem [README — IPv6](README.md#ipv6-support-opt-in) và `tests/test_ipv6.py`.
> Lab 2026-12-03: đã kiểm tra namespace, DHCPv6 và ping VM stateful; preflight bổ sung chặn
> port chưa được agent cấp IPv6 sau khi thêm subnet. Xem [báo cáo lab IPv6](LAB-TEST-IPV6-20261203.md).

- Ngày: 2026-11-20 (cập nhật lần 2: **IPv4 only**, nạp cred từ rc file, gói chung với `net-sync`) · Người thiết kế: Fable 5 (high) · Trạng thái: **thiết kế, chưa code** (Opus code trên nhánh `feature/v2-agent-resync`).
- Baseline tham chiếu: `change_dhcp_ip.py` @ `6e54351` (chỉ còn trong lịch sử `main`; **v2 là bản viết mới hoàn toàn, không phụ thuộc/không tương thích bản cũ** — user chốt 20/11). Review: [REVIEW.md](REVIEW.md). Sketch thuật toán: [review-experiments/exp_format3.py](review-experiments/exp_format3.py). Bước 2 (sync network sang cloud OVN): [DESIGN-NETSYNC.md](DESIGN-NETSYNC.md).
- Mục tiêu tổng (user chốt 20/11): **Bước 1** = tool này chạy trên cloud NGUỒN (ML2/OVS + neutron-dhcp-agent) dời mọi port DHCP về IP cuối/gần cuối subnet. **Bước 2** = `net-sync` tạo network/subnet tương ứng trên cloud ĐÍCH (ML2/OVN, distributed FIP) cùng VLAN, cùng L2 vật lý.
- Môi trường đích của bước 1: OpenStack 2026.1 kolla-ansible, **ML2/OVS + neutron-dhcp-agent (dnsmasq)**, cred admin. Không OVN, không routed network (segment). **Chỉ IPv4** (IPv6 → §17 future).
- Nguồn trích dẫn: `neutron` = neutron stable/2026.1 (`6bdc1a4`), `nlib` = neutron-lib 5.2.0, `sdk` = openstacksdk 4.24.0 (`openstack/`). Dạng `file:line`.
- Ký hiệu: **[SRC]** đọc source · **[TN]** đã thí nghiệm local (fake conn / venv) · **[SL]** suy luận, phải xác nhận ở lab (§14).

## 0. Quyết định user đã chốt (không mở lại)

| # | Quyết định | Mục |
|---|---|---|
| D1 | Đích = IP cuối subnet theo CIDR (v4: broadcast−1), lùi xuống IP gần nhất đặt được, tìm trên toàn CIDR (không giới hạn allocation pool) | §5 |
| D2 | Không đặt được = network addr, broadcast, gateway_ip, fixed IP mọi port, allowed_address_pairs (IP/CIDR) mọi port, IP đã plan cho DHCP port khác, `--exclude`; walk-down = sorted + bisect, không duyệt từng địa chỉ | §5 |
| D3 | Idempotent: port đã ở IP tốt nhất → no-op; chạy lại sau success → plan rỗng | §5.4 |
| D4 | Hiển thị: cột `WHY NOT LAST IP`, không cắt UUID, 1 stream, bảng preflight `NETWORK/SUBNET/PORT/REASON`, khối `FAILED` nhiều dòng | §9 |
| D5 | Ép agent: `remove network from agent` → `add network to agent`, từng agent một; preflight từ chối nếu có port `reserved_dhcp_port`; phát hiện auto-schedule; cảnh báo + đo gap network 1 agent | §3, §4, §6 |
| D6 | Chạy lại đúng lệnh → tự tiếp tục transaction dở; rollback thủ công `--rollback JOURNAL -y` và cũng remove/add; `--dry-run`/`-y` bắt buộc | §3.4, §7, §10 |
| D7 (mới) | **IPv4 only**; subnet IPv6 (mọi mode) bị bỏ qua với WARN, không chặn run | §5, §6 F11, §17 |
| D8 (mới) | Cred từ **rc file** (`--src-rc FILE`), không dùng clouds.yaml; không có `--src-rc` → đọc `OS_*` từ env | §10, §12 |
| D9 (mới) | Một package, hai subcommand `dhcp-move` (tool này) và `net-sync` (bước 2) dùng chung rc/journal/display/ipplan; **không wrapper tên cũ, không đọc journal v1, không giữ cờ/hành vi cũ** | §13 |

## 1. Hành vi Neutron / SDK làm nền (đã đối chiếu source)

### 1.1 Vì sao đổi `fixed_ips` không đủ (C1) và remove/add sửa được

| Sự kiện | Hành vi | Nguồn |
|---|---|---|
| `PUT /ports/{dhcp}` đổi fixed_ips | Agent nhận `port_update_end`, **return ngay** vì `port_requires_dhcp_configuration()` False với `network:dhcp` | neutron `agent/dhcp/agent.py:662-666`; `agent/linux/dhcp.py:65-75`; nlib `constants.py:98-101` |
| `DELETE /agents/{a}/dhcp-networks/{net}` | Xóa binding; **đổi `device_id` port DHCP của agent đó thành `reserved_dhcp_port` TRƯỚC khi notify**; port + IP giữ nguyên | neutron `db/agentschedulers_db.py:405-435` (reserve 414-428, notify 430-435); nlib `constants.py:103` |
| Notify remove | cast `network_delete_end` tới đúng host agent | `api/rpc/agentnotifiers/dhcp_rpc_agent_api.py:256-259` |
| Agent xử lý `network_delete_end` | `disable_dhcp_helper` → tắt metadata-proxy, `driver.disable(retain_port=False)`: SIGTERM dnsmasq, **unplug tap, xóa namespace**, rồi RPC `release_dhcp_port(net, device_id_agent)` | `agent/dhcp/agent.py:595-608, 515-528`; `agent/linux/dhcp.py:347-379, 1907-1914` |
| `release_dhcp_port` | `delete_ports_by_device_id(device_id_agent)` → **không xóa port** vì device_id đã là `reserved_dhcp_port` | `api/rpc/handlers/dhcp_rpc.py:254-264` |
| `POST /agents/{a}/dhcp-networks` | Yêu cầu agent type DHCP + `admin_state_up` (404 `InvalidDHCPAgent`); đã host → 409 `NetworkHostedByDHCPAgent`; bind `force_scheduling=True`; notify `network_create_end` | `db/agentschedulers_db.py:385-403`; nlib `exceptions/dhcpagentscheduler.py:21-32`; `scheduler/dhcp_agent_scheduler.py:182-234` |
| Agent xử lý `network_create_end` | `enable_dhcp_helper` → `configure_dhcp_for_network` (**bỏ qua nếu network `admin_state_up=False`**) → `call_driver('enable')` → `DeviceManager.setup` → `setup_dhcp_port` | `agent/dhcp/agent.py:564-576, 476-512` (495-496); `agent/linux/dhcp.py:1815-1822` |
| `setup_dhcp_port` | Thứ tự: (1) port có `device_id` = của mình, (2) **port ĐẦU TIÊN trong `network.ports` có `device_id == reserved_dhcp_port`**, (3) tạo port mới | `agent/linux/dhcp.py:1715-1754` (1730-1737), `1592-1646`, `1648-1660`, `1662-1680` |
| Adopt port reserved | RPC `update_dhcp_port(device_id=của agent)`; server đặt `binding:host_id=host`, chỉ chấp nhận old device_id ∈ {reserved, của chính host}, host phải đang host network | `api/rpc/handlers/dhcp_rpc.py:301-331` (306, 309-314, 315-320) |
| `network.ports` agent nhận | = **mọi** port của network | `api/rpc/handlers/dhcp_rpc.py:155-172, 195-197` |
| `device_id` agent | `dhcp<uuid5(NAMESPACE_DNS, hostname trước dấu '.')>-<network_id>` (+`-<segmentation_id>` nếu routed) | `common/utils.py:132-140`; `agent/linux/dhcp.py:1507-1513` |
| Agent xử lý update tuần tự theo resource | `each_update_to_next_resource()` → delete rồi create cùng network không chéo | `agent/dhcp/agent.py:651-660` |

→ Vòng remove → add làm dnsmasq + namespace dựng lại từ DB, **đọc fixed_ips hiện tại của port** (`dhcp.py:1655-1659`).

### 1.2 Auto-scheduling có thể chen vào khi network đang bị gỡ (bẫy D5-b)

| Đường kích hoạt | Điều kiện | Nguồn |
|---|---|---|
| Notify `port_create_end` / `subnet_create_end` trên network (VM mới boot!) | `_schedule_network` nếu số agent hosting < `dhcp_agents_per_network`; chọn agent `admin_state_up` + alive chưa host | `dhcp_rpc_agent_api.py:209-220`; `scheduler/dhcp_agent_scheduler.py:265-312` |
| Agent nào đó `sync_state` → `get_active_networks_info` | `auto_schedule_networks(host)` bind **host đó** vào network thiếu agent | `agent/dhcp/agent.py:341-351`; `dhcp_rpc.py:85-93`; `scheduler/dhcp_agent_scheduler.py:39-108` (82-85) |
| Agent chết (> `agent_down_time`×2) | server tự remove (notify=False) + reschedule | `db/agentschedulers_db.py:294-360, 108-109`; `conf/agent/database/agents_db.py:23` (75 s) |
| `port_update_end`, `network_update_end` | **không** kích schedule | `dhcp_rpc_agent_api.py:209-213` |

Hệ quả: trong cửa sổ "đã remove, chưa add", network có thể được add lại (vào chính agent vừa gỡ, hoặc agent thứ ba). Agent nào add vào cũng **adopt port reserved của ta**. §3 chọn thứ tự bước để mọi adopt đều plumb **IP mới**.

### 1.3 Neutron chấp nhận IP nào, trả lỗi gì

| Điều kiện | Nguồn | Tool |
|---|---|---|
| Trong CIDR; v4 ≠ network ≠ broadcast | `ipam/utils.py:20-26`; gọi từ `db/ipam_backend_mixin.py:429-433` | loại trước |
| Không kiểm allocation pool với IP chỉ định; chỉ kiểm unique + `check_subnet_ip` | `ipam/drivers/neutrondb_ipam/driver.py:137-155, 231-243` | IP ngoài pool hợp lệ; IPAM tự cấp chỉ bốc trong pool (ngẫu nhiên, `driver.py:213-216`) |
| Không cấm `fixed_ip == gateway_ip` | `db/ipam_backend_mixin.py:460-466` | tự loại gateway |
| IP đã cấp → `IpAddressAlreadyAllocated` = **409** | `ipam/exceptions.py:34-35`; nlib `exceptions/__init__.py:71` | M4: replan 1 lần |
| IP sai subnet → `InvalidIpForSubnet` = **400** | nlib `exceptions/__init__.py:316` | lỗi tool |
| Policy `update_port:fixed_ips:ip_address` = ADMIN_OR_SERVICE ∨ NET_OWNER_MEMBER | `conf/policies/port.py:538-545` | cần admin (agent API cũng admin-only) |
| `If-Match: revision_number=N` (ext `revision-if-match`) | `api/api_common.py:37-62`; `extensions/revisionifmatch.py` | update CAS |
| dnsmasq `--dhcp-range=…,static` cho **cả CIDR** | `agent/linux/dhcp.py:470-500` (477, 498-500) | IP ngoài pool vẫn phục vụ |

### 1.4 SDK 4.24.0 — tên hàm dùng (đã kiểm chữ ký)

| Gọi | Ghi chú | Nguồn (sdk) |
|---|---|---|
| `conn.network.agents(agent_type='DHCP agent', host=…, is_alive=…, is_admin_state_up=…)` | map `is_alive→alive`; attrs `host`, `is_alive`, `is_admin_state_up`, `last_heartbeat_at` | `network/v2/_proxy.py:598-614`; `network/v2/agent.py:40-50, 66-74` |
| `conn.network.network_hosting_dhcp_agents(network)` | GET `/networks/{id}/dhcp-agents` | `_proxy.py:719-735`; `agent.py:170-182` |
| `conn.network.add_dhcp_agent_to_network(agent, network)` / `remove_dhcp_agent_from_network(agent, network)` | POST/DELETE `/agents/{id}/dhcp-networks[/{net}]` | `_proxy.py:687-717`; `agent.py:98-113` |
| `conn.network.ports(network_id=…, device_owner=…, device_id=…)` | | `_proxy.py:4154-4175`; `network/v2/port.py:30-57` |
| `conn.network.get_port(id)`; `conn.network.update_port(id, if_revision=N, fixed_ips=[…])` | `if_revision` → `If-Match: revision_number=N` | `_proxy.py:4136-4193, 219-226` |
| Port attrs | `device_id`, `device_owner`, `binding_host_id`, `status`, `fixed_ips`, `allowed_address_pairs` | `port.py:62, 65, 96, 98, 112, 161` |
| `conn.network.networks(project_id=…, name=…)`, `conn.network.subnets(network_id=…)` | | `_proxy.py:3259`, `7691` |
| `conn.identity.find_project(name_or_id)`, `conn.identity.projects()` | | `identity/v3/_proxy.py:1104-1154` |
| `openstack.connect(load_yaml_config=False, load_envvars=False, auth_type='password', auth={…}, region_name=…, interface=…, cacert=…, verify=…)` | nạp cred tường minh, không đụng clouds.yaml/env **[TN venv]** | `openstack/__init__.py:66-110`; `config/loader.py:174-200` |
| Exceptions | `BadRequestException` 400, `NotFoundException` 404, `ForbiddenException` 403, `ConflictException` 409 | `openstack/exceptions.py:137-150` |

## 2. Kiến trúc tổng quan

```
cli(dhcp-move) ─► rc.load ─► selection ─► inventory (ports/subnets/agents per network) ─► preflight ─► plan (ipplan)
      │                                                                                                   │
      └── journal (resume/lock) ◄──────────────── engine (per-port state machine) ◄───────────────────────┘
                                                     │ neutron_ops (SDK wrapper, fake-able)
                                                     │ verify (API poll, optional --verify-cmd)
                                                     └ display (tables, FAILED block)
```

Một lần chạy = một **transaction** (journal). Đơn vị thực thi = **một port DHCP** (= một agent trên một network). Tuần tự, không song song. Trong cùng network, port thứ 2 chỉ bắt đầu khi port thứ 1 `applied` + `--pause`.

## 3. Thứ tự bước mỗi port và state machine

### 3.1 So sánh hai thứ tự

| Tiêu chí | **A: update fixed_ips → remove → add** (CHỌN) | B: remove → update fixed_ips (port reserved) → add |
|---|---|---|
| Bất biến sau `remove` | DB đã có IP mới ⇒ **mọi** adopt (agent ta hay agent khác do auto-schedule §1.2) đều plumb IP mới (`dhcp.py:1655-1659`) | Adopt giữa remove và update plumb **IP cũ** → phải phát hiện và quay lại remove; VM boot liên tục có thể lặp |
| Trạng thái API mơ hồ | `device_id=agent ∧ fixed=after`: journal step phân biệt (step `ip_updated` ⇒ luôn cycle) | `device_id=agent ∧ fixed=after`: không phân biệt adopt trước/sau update → luôn phải cycle lại |
| Crash xấu nhất | Sau update, trước remove: DB trống IP cũ, dnsmasq còn nghe IP cũ → trùng IP nếu VM mới bốc đúng IP cũ, **tới khi rerun** | Sau remove, trước update: agent này không phục vụ DHCP tới rerun (network 1 agent: mất DHCP); không trùng IP |
| 409 khi update | Thấy ở bước 1, chưa đụng agent → replan rẻ | Thấy sau khi đã gỡ agent |
| Số lần gỡ dnsmasq | Đúng 1 | ≥ 1 |

**Chọn A.** Bất biến "sau remove, DB đã đúng" làm race auto-schedule vô hại; 409 phát hiện trước khi chạm agent. Thu hẹp cửa sổ crash: ghi journal `step=ip_updated` **trước** khi gọi update, gọi remove **ngay** sau update không I/O xen giữa, khối `FAILED` in "RERUN NOW" khi dừng ở step này, rerun tự tiếp (§3.4).

### 3.2 Các bước cho một port (apply)

| Bước | Hành động (API) | Điều kiện trước | Ghi journal | Kiểm sau |
|---|---|---|---|---|
| P0 `pending` | — | plan có entry | — | — |
| P1 `ip_updated` | `update_port(id, if_revision=rev, fixed_ips=after)` | `fixed==before`, `device_id==agent`, `rev==revision_before` (re-get ngay trước) | `step=ip_updated` **trước** khi gọi; xong ghi `revision_after` | re-get `fixed==after` (409 → §8) |
| P2 `removed` | `remove_dhcp_agent_from_network(agent, net)` | — | `step=removed`, `removed_at` | re-get `device_id==reserved_dhcp_port`; chờ `status==DOWN` tối đa `--agent-timeout` (chỉ đo gap; timeout → WARN, đi tiếp vì agent xử lý tuần tự `agent.py:651-660`) |
| P3 `added` | `add_dhcp_agent_to_network(agent, net)` | hosting set hiện tại ⊆ hosting_before (có agent lạ → FAILED, không add) | `step=added`, `added_at` | 409 `NetworkHostedByDHCPAgent` **cho chính agent này** = đã auto-add lại → coi thành công, đi P4 |
| P4 `applied` | poll verify (§4) | — | `step=applied`, `active_at`, `gap_seconds` | hosting set == hosting_before; không còn port reserved |
| `skipped` | — | plan `after==before` | `step=skipped` | in `SKIP (already at target)` (L4) |
| `error` | — | exception/timeout | giữ step cuối + `error`, journal `apply_incomplete` | FAILED (§9.4), exit 4 |

Rollback chạy đúng máy này với `before`/`after` hoán vị, bước `rb_ip_updated / rb_removed / rb_added / restored`, duyệt entries **ngược**, chỉ entries có `apply.step ∈ {ip_updated, removed, added, applied}`. Rollback **luôn** remove/add.

### 3.3 Phân tích crash tại từng điểm (A)

| Crash sau | Trạng thái | Rerun thấy gì → làm gì | Nguy cơ tới khi rerun |
|---|---|---|---|
| ghi `ip_updated`, trước update | DB before, dnsmasq cũ | `fixed==before, device_id==agent` → P1 lại | không |
| update, trước remove | DB after, dnsmasq **IP cũ** | `fixed==after, device_id==agent`, step `ip_updated` → P2 | trùng IP nếu VM mới bốc IP cũ — cảnh báo đỏ, rerun ngay |
| remove, trước add | reserved; agent khác (nếu có) vẫn chạy | `device_id==reserved` → P3; nếu đã auto-add lại → P4 | network 1 agent: mất DHCP tới rerun/auto-add |
| add, trước verify | agent đang dựng | → P4 | không |
| verify timeout | không rõ | `error`, exit 4; rerun poll lại | — |

### 3.4 Reconcile khi rerun (apply và rollback)

Rerun = chạy lại **đúng lệnh** với `-y`. Tool tìm trong `--journal-dir` journal `status ∈ {in_progress, apply_incomplete}` có `selection` chuẩn hóa (**auth_url + project_id của cred**, project IDs, network IDs, exclude) bằng selection hiện tại → `RESUMING journal <path>`. Journal dở selection **khác** nhưng chạm cùng network → từ chối (exit 3). Khóa `<journal-dir>/.lock` (O_EXCL + PID).

| Journal step | Quan sát (`fixed`, `device_id`) | Hành động |
|---|---|---|
| `pending`/không có | `before`, agent | plan lại entry |
| `ip_updated` | `before`, agent | P1 lại |
| `ip_updated` | `after`, agent | P2 (cycle bắt buộc) |
| `ip_updated`/`removed` | `after`, reserved | P3 |
| `removed`/`added` | `after`, agent (của ta) | P4 |
| bất kỳ | `after`, device_id của **agent khác** | FAILED "adopted by agent X" + hướng dẫn thủ công |
| bất kỳ | `fixed` ∉ {before, after} / port mất / đổi network / đổi device_owner | FAILED, không ghi đè |

## 4. Xác nhận agent đã nhận port mới (API) + hook data-plane

### 4.1 Tín hiệu API

| Tín hiệu | Chứng minh | Nguồn |
|---|---|---|
| `port.device_id == dhcp<uuid5(host)>-<net>` | agent trên `host` đã adopt | `dhcp.py:1648-1660`; `dhcp_rpc.py:301-331`; `common/utils.py:132-140` |
| `port.binding_host_id == host` | cùng RPC | `dhcp_rpc.py:306` |
| `port.status == ACTIVE` | OVS agent thấy tap plug → `provisioning_complete(L2)`; port DHCP không có DHCP provisioning block | `plugins/ml2/rpc.py:330-349, 73-79`; `plugins/ml2/common/constants.py:19-30`; `plugins/ml2/plugin.py:1599-1620` |
| `port.fixed_ips == after` | IP plumb = IP DB lúc adopt | `dhcp.py:1655-1659, 1742-1750` |
| agent ∈ `network_hosting_dhcp_agents(net)` | binding tồn tại | `db/agentschedulers_db.py:362-383` |
| không còn port `reserved_dhcp_port` trên network | | `ports(network_id, device_id='reserved_dhcp_port')` |

`applied` = cả 6 đúng. Poll 2 s, `--agent-timeout` mặc định **120 s**. Timeout → `error`, exit 4, không rollback tự động. ACTIVE không chứng minh dnsmasq nghe IP mới (rủi ro nhỏ: dnsmasq chết sau spawn → log agent) → hook:

### 4.2 Hook data-plane `--verify-cmd TEMPLATE` (tùy chọn) — CHỌN

| | Thiết kế |
|---|---|
| Cú pháp | `--verify-cmd 'ssh {host} sudo ip netns exec qdhcp-{network_id} ip -br addr show | grep -wq {ip}'`; placeholder `{host} {network_id} {port_id} {ip} {ips}` |
| Khi chạy | sau khi API verify đạt, mỗi port 1 lần, `subprocess.run(shell=True, timeout=--verify-timeout 30)`; rc≠0 → `error` (journal `applied_api_only`) |
| Mặc định | không chạy; tool **luôn in** lệnh kiểm tay (`ip netns exec qdhcp-<net> ip -br addr`, `ps -ef \| grep dnsmasq \| grep <net>`, `grep -E "reserved|Starting network <net>" /var/log/kolla/neutron/dhcp-agent.log`) |
| Lý do | tool chạy từ deployment node (có SSH tới network node); template không ràng buộc cách truy cập; unit test fake `subprocess` |

## 5. Chọn IP đích (`ipplan`, IPv4)

### 5.1 Biên và địa chỉ không đặt được

| Loại | Quy tắc | Nguồn/Lý do |
|---|---|---|
| `last_usable(net)` | prefixlen ≤ 30 → broadcast−1; /31 → địa chỉ cuối; /32 → không có (skip+warn) | `ipam/utils.py:24-26`; L5 |
| `first_usable(net)` | network+1 (mọi prefixlen — bảo thủ) | L5 |
| gateway_ip | loại | §1.3 |
| fixed IP mọi port trên network (kể cả DHCP khác, reserved, DOWN) | loại | `neutrondb_ipam/driver.py:144-149` |
| `allowed_address_pairs` (host IP hoặc CIDR) mọi port | IP → loại; CIDR ≤ 256 → liệt kê; lớn hơn (vd `0.0.0.0/0`) → range `(a,b)`; chỉ pair v4 trong CIDR subnet | VIP VRRP/keepalived |
| IP đã plan cho DHCP port khác | loại (`dhcp-plan`) | D2 |
| `--exclude IP|CIDR|A-B` (lặp) | loại (`exclude`) | M8 |
| Subnet IPv6 | **bỏ qua hoàn toàn** (WARN `IPv6 out of scope`), fixed_ip v6 của port DHCP giữ nguyên trong `after` | D7 |

### 5.2 Thuật toán walk-down

```
occupied[subnet_id] = {int(ip): rec} ∪ ranges[(a,b)] = rec     # rec = {kind, port_id, port_name, device_owner|cidr}
runs = merge(sorted(occupied) ∪ ranges) → list[(lo,hi)]         # O(n log n) một lần
c = last_usable
while c >= first_usable:
    if c == self_ip: return c                                   # D3
    i = bisect(runs, c); if c not in runs[i]: return c
    c = runs[i].lo - 1                                          # nhảy qua cả dãy bị chiếm
return None → issue "no assignable address"
```

Chi phí O(log n) mỗi bước nhảy; 2^20 địa chỉ chiếm liên tiếp: 565 ms với bản sketch, kỳ vọng < 50 ms với run-merge [TN exp_format3].

### 5.3 `why_not_last`

| Giá trị | Khi |
|---|---|
| `-` | target == last_usable (kể cả no-op) |
| `<ip>: used by port <name|uuid> (<device_owner>)` | port |
| `<ip>: allowed_address_pair of port <name|uuid>` / `inside allowed_address_pair <cidr> of port …` | aap / aap-range |
| `<ip>: gateway` · `<ip>: taken by DHCP port <name|uuid> in this plan` · `<ip>: excluded by --exclude` | gateway / dhcp-plan / exclude |

`<name|uuid>`: tên port nếu có, không thì UUID đầy đủ.

### 5.4 Idempotent (H1, D3)

`pick(self_ip)`: gặp `self_ip` trước IP trống cao hơn → giữ; entry không đổi → `skipped`. Chạy lại sau success → "No IP changes planned", exit 0, không tạo journal.

## 6. Preflight

Chạy ở cả `--dry-run` và `-y`; ERROR → exit 3, không ghi gì.

| # | Kiểm | Cách | Mức | Finding |
|---|---|---|---|---|
| F0 | Cred | nạp rc/env (§12); thiếu biến bắt buộc → exit 2; `identity` token thử 1 lần | ERROR | D8 |
| F1 | Admin | `agents(agent_type='DHCP agent')` → 403 → ERROR "admin credentials required" | ERROR | policy |
| F2 | Projects | `identity.find_project` từng token (403 → thử `networks(project_id=<uuid>)`); tên project qua `identity.projects()` try/except | WARN | M1 |
| F3 | Network theo tên **sau** lọc project | `networks(project_id=…)` rồi khớp; ambiguous → ERROR | ERROR | M3 |
| F4 | Ports theo network | `ports(network_id=n)` từng network | — | M5 |
| F5 | Network `admin_state_up` | False → ERROR | ERROR | `agent.py:495-496` |
| F6 | Routed network | subnet có `segment_id` → ERROR | ERROR | `common/utils.py:138-140` |
| F7 | Port reserved sẵn | `ports(network_id, device_id='reserved_dhcp_port')` ≠ ∅ → ERROR | ERROR | D5-a |
| F8 | Map port→agent | expected device_id = `dhcp<uuid5(host.split('.')[0])>-<n>`; port không khớp → ERROR "orphan"; agent hosting không có port → WARN | ERROR/WARN | H2 |
| F9 | Agent sống | `is_alive and is_admin_state_up`; `last_heartbeat_at` < 75 s | ERROR | H2 |
| F10 | Số agent | 1 → WARN "single DHCP agent: DHCP gap" | WARN | D5-c |
| F11 | Subnet | `enable_dhcp=False` → skip entry (INFO); **IPv6 → skip + WARN "IPv6 out of scope"**; /32 → skip + WARN | WARN | M2, D7 |
| F12 | Owner/network | `device_owner=='network:dhcp'`, `network_id`, `fixed_ips==before` (re-get trước apply) | ERROR | v1 |
| F13 | Provider | `provider:network_type ∈ {flat, vlan}` → WARN "physical devices may use the top addresses; consider --exclude" | WARN | M8 |
| F14 | `--exclude` | parse; sai → exit 2 | — | M8 |
| F15 | Journal dở | §3.4 | ERROR | D6 |
| F16 | Impact (dry-run) | §11 | WARN | H3 |

## 7. Journal v2

```json
{ "schema": 2, "tool": "dhcp-move", "tool_version": "2.0.0", "transaction_id": "<uuid4>", "created_at": "...", "updated_at": "...",
  "cloud": {"auth_url": "https://…:5000", "username": "admin", "project_name": "admin", "region": "RegionOne"},
  "status": "in_progress|applied|apply_incomplete|rolled_back|rollback_incomplete",
  "selection": {"project_ids": [...], "network_ids": [...], "exclude": ["10.0.0.250-10.0.0.254"]},
  "ports": [ {
    "network_id": "...", "network_name": "...", "project_id": "...", "project_name": "...",
    "port_id": "...", "port_name": "", "agent": {"id": "...", "host": "net1", "device_id": "dhcp<uuid5>-<net>"},
    "hosting_agents_before": ["..."], "subnet_names": {"<sid>": "sub-v4"},
    "before": [{"subnet_id": "...", "ip_address": "..."}], "after": [...],
    "last_ip_occupant": {"<sid>": {"ip": "10.0.0.254", "kind": "port", "port_id": "...", "port_name": "...", "device_owner": "compute:nova"}},
    "why_not_last": {"<sid>": "10.0.0.254: used by port vm-web-01 (compute:nova)"},
    "revision_before": 17, "revision_after": 18,
    "apply":    {"step": "pending|ip_updated|removed|added|applied|skipped|error", "removed_at": "...", "added_at": "...", "active_at": "...", "gap_seconds": 8.4, "verify_cmd_rc": 0, "error": null},
    "rollback": {"step": null},
    "history": [{"at": "...", "phase": "apply", "step": "ip_updated", "detail": "rev 17->18"}]
  } ] }
```

| Điểm | Thiết kế |
|---|---|
| Ghi file | `os.open(tmp, O_WRONLY|O_CREAT|O_EXCL, 0o600)` → fsync → `os.replace` (L1); **không bao giờ** ghi password |
| Tên | `dhcp-move-<transaction_id>.json` trong `--journal-dir` (áp dụng cả rollback, L6) |
| Journal v1 (`schema: 1`) | **không đọc** (`schema != 2` → exit 2 "unsupported journal schema"); bản cũ không còn trên nhánh feature |
| Đọc journal trước khi connect | validate schema/path trước → M7 |

## 8. Race 409 khi apply (M4)

P1 ném `ConflictException` (`IpAddressAlreadyAllocated`) hoặc precondition (If-Match): in `CONFLICT … replanning once` → lấy lại `ports(network_id)`, dựng lại `occupied` subnet đó (cộng IP đã plan trong run), `pick` lại → đích mới ≠ cũ → cập nhật entry/journal, P1 lại **một lần**; vẫn lỗi → `error`, FAILED, exit 4. Không replan sau P2.

## 9. Hiển thị (D4)

| Thành phần | Quy tắc |
|---|---|
| Stream | toàn bộ **stdout**, `flush=True`; stderr chỉ traceback (exit 1) |
| Bảng | cột cuối không giới hạn; **không cắt** UUID; tên rỗng → UUID |
| Plan | `PROJECT NETWORK SUBNET PORT AGENT CURRENT IP TARGET IP WHY NOT LAST IP`; 2 IP cùng subnet → 2 dòng (L3); no-op → `(no change)`; dòng tổng `PLAN: N ports to change, S skipped, W warnings` |
| Preflight | `LEVEL NETWORK SUBNET PORT REASON`; IP dạng `10.0.0.2, 10.0.0.3` |
| Tiến trình | `[3/8] net=<name> (<uuid>) port=<uuid> agent=<host>  P1 fixed_ips 10.0.0.2 -> 10.0.0.254  rev 17->18` … `P4 ACTIVE after 8.4s (DHCP gap on <host>: 8.4s API-observed)`; `SKIP (already at target)` |
| Rollback preview | CURRENT từ `get_port` thật (M6); cột STEP |
| FAILED | khối nhiều dòng + exit 4/5 |

### 9.4 Mẫu FAILED

```
FAILED at port 2/4  network=net-two-agents (4444…)  subnet=sub2 (2222…)  port=5555…  agent=net2
  step        : ip_updated (fixed_ips already 10.5.0.253 in DB; dnsmasq on net2 still serves 10.5.0.3)  <- RERUN NOW
  change      : 10.5.0.3 -> 10.5.0.253
  reason      : ConflictException: IP address 10.5.0.253 already allocated in subnet 2222… (replan also failed)
  applied     : 1 port   dddd…  net1  10.5.0.2 -> 10.5.0.254  (ACTIVE)
  not applied : 2 ports  (pending)
  journal     : ./journals/dhcp-move-<tx>.json
  continue    : neutron-migrate dhcp-move --src-rc src-openrc.sh --network 4444… -y     (same command; resumes automatically)
  rollback    : neutron-migrate dhcp-move --src-rc src-openrc.sh --rollback ./journals/dhcp-move-<tx>.json -y
```

## 10. CLI, exit code

`neutron-migrate dhcp-move [options]` — CLI mới duy nhất (không wrapper, không cờ tương thích).

| Flag | Mặc định | Ý nghĩa |
|---|---|---|
| `--dry-run` / `-y` (bắt buộc 1) | — | preview / apply |
| `--src-rc FILE` | (env `OS_*`) | rc file cloud nguồn (§12) |
| `--project NAME|ID` (lặp), `--network NAME|ID` (lặp), `--journal-dir DIR` | — / `./journals` | chọn network nguồn; chỉ IPv4 |
| `--exclude IP\|CIDR\|A-B` (lặp) | ∅ | D2/M8 |
| `--pause SECONDS` | 5 | nghỉ giữa 2 port |
| `--agent-timeout SECONDS` | 120 | §4.1 |
| `--verify-cmd TEMPLATE`, `--verify-timeout` | none / 30 | §4.2 |
| `--rollback JOURNAL` | — | không kết hợp filter; đọc journal trước khi connect; chỉ `schema: 2` |
| `--down-timeout SECONDS` | 15 | P2: chờ port DOWN sau remove; quá hạn → WARN, vẫn add (§18) |
| `--heartbeat-max-age SECONDS` | 75 | F9 (§18) |

| Exit | Nghĩa |
|---|---|
| 0 | dry-run / apply / rollback xong / không có gì |
| 1 | lỗi không lường |
| 2 | sai tham số / rc thiếu biến / journal sai schema |
| 3 | preflight ERROR — chưa sửa gì |
| 4 | apply dở — journal `apply_incomplete` |
| 5 | rollback dở |

## 11. Cảnh báo ảnh hưởng trong dry-run (H3)

| Tool **biết** (API) | Tool **không biết** → in "unknown, check dhcp_agent.ini" |
|---|---|
| Số port VM trên subnet (`device_owner` bắt đầu `compute:`) | `enable_isolated_metadata`, `force_metadata` (`conf/agent/dhcp.py:42-60`) |
| Subnet **isolated**: không có port `network:router_interface` mang IP = gateway (`dhcp.py:1422-1442`) → nếu isolated: metadata route via DHCP IP **if** enable_isolated_metadata (`dhcp.py:1273-1288`) | `dhcp_lease_duration` (86400, `conf/common.py:87-89`), `dhcp_renewal_time`/`dhcp_rebinding_time` (`dhcp.py:523-529`) |
| Subnet không `dns_nameservers` và ≥ 2 port DHCP → dnsmasq quảng bá IP DHCP làm DNS (`dhcp.py:1350-1370`) | — |
| Số agent hosting (1 → gap) | — |

Mẫu: `IMPACT net-a/sub-v4-a: 37 VM ports; subnet isolated -> metadata route & DNS may point to old DHCP IP until lease renew (T1 = lease/2, default 86400 s => up to 12 h; REBIND at T2 reaches new server). Run off-hours; on VMs: dhclient -r && dhclient.`

## 12. Nạp credential từ rc file (`rc.py`, dùng chung với `net-sync`)

| Bước | Thiết kế | Lý do |
|---|---|---|
| Đọc trước | file tồn tại, ≤ 64 KiB, không phải thư mục; quét regex `^\s*read\b` (devstack-style `read -sr OS_PASSWORD_INPUT`) → `prompts=True` | biết trước file sẽ hỏi mật khẩu |
| Chạy | `subprocess.run(['bash','-c','set -a; source "$1"; env -0', '_', FILE], stdin=DEVNULL, capture_output=True, timeout=15, env={'PATH','HOME','LANG', **OS_PASSWORD nếu user đã export})` | `set -a` export mọi biến; `env -0` tách NUL (giá trị có xuống dòng vẫn đúng); stdin đóng → `read` trả EOF ngay, không treo |
| Lọc | chỉ giữ key `OS_*`; bỏ các dòng khác | không rò env máy |
| Bắt buộc | `OS_AUTH_URL`, `OS_USERNAME`, `OS_PASSWORD` (hoặc `OS_TOKEN`/`OS_APPLICATION_CREDENTIAL_*`), `OS_PROJECT_NAME|OS_PROJECT_ID`, `OS_USER_DOMAIN_NAME|ID`, `OS_PROJECT_DOMAIN_NAME|ID`; tùy chọn `OS_REGION_NAME`, `OS_INTERFACE|OS_ENDPOINT_TYPE`, `OS_CACERT`, `OS_INSECURE`, `OS_AUTH_TYPE|OS_AUTH_PLUGIN` | kolla `admin-openrc.sh` xuất đủ (`OS_PROJECT_DOMAIN_NAME, OS_USER_DOMAIN_NAME, OS_PROJECT_NAME, OS_USERNAME, OS_PASSWORD, OS_AUTH_URL, OS_INTERFACE=internal, OS_IDENTITY_API_VERSION=3, OS_REGION_NAME, OS_AUTH_PLUGIN=password`) |
| Thiếu mật khẩu | `OS_PASSWORD` rỗng ∧ `prompts=True`: nếu stdin là tty → `getpass('OS_PASSWORD for <file>: ')`; không tty → exit 2 "rc prompts for password; export OS_PASSWORD" | không bao giờ echo |
| Kết nối | `openstack.connect(load_yaml_config=False, load_envvars=False, auth_type=…, auth={auth_url, username, password, project_name/id, user_domain_*, project_domain_*}, region_name, interface, cacert, verify=not OS_INSECURE)` **[TN venv `get_one`]** | không đụng clouds.yaml, không rò env sang SDK |
| Không có `--src-rc` | đọc `OS_*` từ `os.environ` cùng bộ lọc/bắt buộc | D8 |
| Bí mật | `RcCreds.__repr__` che `password`; log/journal/FAILED chỉ `auth_url`, `username`, `project`; exception SDK được lọc chuỗi password trước khi in | |
| Nền tảng | cần `bash` (deployment node Linux); không có → exit 2 | |

## 13. Cấu trúc package & unit test

### 13.1 Package `neutron_migrate/` (D9)

| Module | Hàm chính | Dùng bởi |
|---|---|---|
| `cli.py` | `main(argv)`: subparsers `dhcp-move`, `net-sync` | cả hai |
| `rc.py` | `load_rc(path) -> RcCreds`, `creds_from_env()`, `connect(creds)` | cả hai |
| `journal.py` | `Journal.load/new/save` (chỉ schema 2), `find_resumable(dir, tool, selection)`, `Lock` | cả hai |
| `display.py` | `table`, `print_issues`, `print_failed`, `redact` | cả hai |
| `ipplan.py` | `last_usable`, `first_usable`, `build_occupied(ports, subnets, exclude, cloud)`, `merge_runs`, `pick` (walk-down), `pick_up` (walk-up, net-sync), `why_not_last`, `why_not_first`, `parse_exclude` | cả hai |
| `neutron_ops.py` | `NeutronOps(conn)` wrapper mọi gọi SDK (agents, hosting, ports_of, subnets_of, update_fixed_ips, remove/add agent, create/delete network/subnet, set_tags, find_extension) | cả hai |
| `dhcpmove/{selection,inventory,preflight,planner,engine,verify}.py` | như bản trước | dhcp-move |
| `netsync/…` | [DESIGN-NETSYNC.md](DESIGN-NETSYNC.md) §2 | net-sync |
| `tests/fake_cloud.py` | `FakeCloud` (ports/subnets/networks/agents/bindings/extensions/tags; giả lập reserve/adopt/ACTIVE, 409, scheduler re-add, agent thứ 3, stale reserved; OVN metadata port auto-create + IPAM pool) | cả hai |
| `pyproject.toml` | entry point `neutron-migrate = neutron_migrate.cli:main` | |

Lý do một package: cùng quy tắc chọn IP (ipplan: walk-down cho DHCP, walk-up cho metadata), cùng journal/resume/rollback/lock, cùng display, cùng rc; hai subcommand vì hai cloud/hai đối tượng (port vs network). File `change_dhcp_ip.py` cũ bị gỡ khỏi nhánh feature (còn trong lịch sử `main`); không có lớp tương thích.

### 13.2 Unit test (pytest, không chạm cloud)

| Test | Kiểm | Ref |
|---|---|---|
| `test_last_usable_v4_24_is_254`, `_v4_31_is_last`, `_v4_32_none` | biên v4 | D1, L5 |
| `test_pick_skips_vm_port_and_explains` | `used by port X (compute:nova)` | D1, D4 |
| `test_pick_skips_aap_ip_and_cidr_range` · `test_pick_skips_gateway` · `test_pick_skips_exclude_range` · `test_pick_reserves_for_other_dhcp_port_in_plan` | | D2, M8 |
| `test_pick_idempotent_self_ip` · `test_second_run_plans_nothing` | | H1/D3 |
| `test_walkdown_runs_not_addresses` | 2^20 chiếm liên tiếp < 100 ms, số vòng ≤ số run | L2 |
| `test_ipv6_subnet_skipped_with_warning_not_error` | v6 (mọi mode) bỏ qua, v6 fixed_ip giữ nguyên trong `after` | D7, M2 |
| `test_project_403_falls_back_to_ids` · `test_network_name_resolved_after_project_filter` · `test_ports_queried_per_network` | | M1, M3, M5 |
| `test_preflight_refuses_stale_reserved_port` · `_dead_or_admin_down_agent` · `_orphan_dhcp_port` · `_network_admin_down` · `_routed_network` | | D5-a, H2, F5, F6 |
| `test_preflight_warns_single_agent_and_flat_vlan` | | D5-c, M8 |
| `test_expected_device_id_uses_short_hostname` | | `common/utils.py:136` |
| `test_apply_order_update_remove_add_verify` · `test_apply_writes_ip_updated_before_update_call` · `test_apply_uses_if_revision` | | §3 |
| `test_apply_never_two_agents_same_network_concurrently` · `test_pause_between_ports` | | H4 |
| `test_add_409_same_agent_treated_as_success` · `test_third_agent_adopts_reserved_port_fails_before_add` | | D5-b |
| `test_verify_requires_device_id_host_status_fixed_ips_hosting_no_reserved` · `test_verify_timeout_marks_error_exit_4` · `test_verify_cmd_template_and_failure` · `test_gap_seconds_recorded` | | §4 |
| `test_resume_same_selection_continues_from_each_step` · `test_resume_refuses_other_selection_same_network` · `test_resume_detects_adoption_by_other_agent` · `test_lock_prevents_concurrent_run` · `test_resume_selection_includes_cloud_identity` | | D6 |
| `test_conflict_409_replans_once_then_fails` | | M4 |
| `test_rollback_reverse_order_and_cycles_agent` · `test_rollback_preview_uses_live_current_ip` · `test_rollback_reads_journal_before_connect` · `test_rollback_rejects_schema_1_exit_2` | | D6, M6, M7, D9 |
| `test_journal_tmp_created_0600` · `test_journal_dir_used_for_rollback_relative_path` · `test_journal_never_contains_password` | | L1, L6, D8 |
| `test_plan_table_two_ips_same_subnet_two_rows` · `test_plan_table_full_uuid_no_truncation` · `test_preflight_table_ips_as_list` · `test_skip_line_printed_for_noop` · `test_failed_block_fields` · `test_all_output_single_stream_order` | | D4, L3, L4 |
| `test_impact_warning_isolated_subnet_and_dns` | | H3 |
| `test_rc_load_kolla_openrc` (file giả, bash thật) · `test_rc_filters_non_os_vars` · `test_rc_prompting_file_without_tty_exits_2` · `test_rc_prompting_file_with_tty_uses_getpass` · `test_rc_missing_required_var_exits_2` · `test_rc_env_fallback_when_no_flag` · `test_rc_repr_redacts_password` · `test_connect_called_with_explicit_auth_no_yaml_no_env` | | D8, §12 |
| `test_exit_codes` | | §10 |

## 14. Kế hoạch test lab (kolla ML2/OVS, `dhcp_agents_per_network=2` rồi `=1`)

Lab: `lab-ovsdhcp-1` (203.0.113.211) + `lab-ovsdhcp-2` (203.0.113.213) từ [Lab/ovs-dhcp-lab/01-outer-vms.sh](../Lab/ovs-dhcp-lab/01-outer-vms.sh). Chạy tool từ node 1: `--src-rc /etc/kolla/admin-openrc.sh`. `$NET/$SUB` = network/subnet test; `$A1 $A2` = agent ID. Ghi `LAB-TEST-V2.md`: lệnh nguyên văn + output.

| # | Mục tiêu | Lệnh / quan sát | Kỳ vọng |
|---|---|---|---|
| L0 | Baseline | `openstack port list --network $NET --device-owner network:dhcp --long -c ID -c "Fixed IP Addresses" -c device_id -c Status`; mỗi node `sudo ip netns exec qdhcp-$NET ip -br addr`; `ps -ef \| grep dnsmasq \| grep $NET` | 2 port `.2/.3` |
| L1 | Dry-run + impact | `neutron-migrate dhcp-move --src-rc /etc/kolla/admin-openrc.sh --network $NET --dry-run` | bảng plan; IMPACT; exit 0 |
| L1b | rc | `cp /etc/kolla/admin-openrc.sh /tmp/rc-prompt.sh; sed -i 's/^export OS_PASSWORD=.*/read -sr OS_PASSWORD_INPUT; export OS_PASSWORD=$OS_PASSWORD_INPUT/' /tmp/rc-prompt.sh; … --src-rc /tmp/rc-prompt.sh --dry-run </dev/null` | exit 2 "rc prompts for password"; với tty → getpass |
| L2 | Apply 2 agent | VM loop `while true; do date +%T; sudo dhclient -r eth0; sudo timeout 5 dhclient -1 -v eth0 2>&1 \| grep -E "DHCPACK\|timed"; sleep 1; done`; `… --network $NET --pause 10 -y` | P1..P4, `ACTIVE after Ns`; VM không `timed out`; IP `.254/.253` trên ns; log `grep -E "Starting network $NET\|reserved" /var/log/kolla/neutron/dhcp-agent.log` |
| L3 | Idempotent | `… --dry-run` lần 2 | `No IP changes planned` |
| L4 | Không trùng IP cũ | `openstack port create --network $NET --fixed-ip subnet=$SUB,ip-address=10.x.x.2 p-old`; từ VM `arping -D -I eth0 10.x.x.2 -c 3` | 1 MAC |
| L5 | 409 replan | tạo `p-steal` ở TARGET giữa dry-run và `-y` | `CONFLICT … replanning once`, đích `.252` |
| L6 | Crash sau P1 + resume | Ctrl-C khi thấy `P1`; chạy lại đúng lệnh | `RESUMING`, P2-P4 |
| L7 | Crash sau P2 + auto-add | kill sau `P2`; `openstack port create --network $NET p-trigger`; rerun | P4 hoặc 409-add coi thành công |
| L8 | Agent thứ 3 | nếu có 3 agent, lặp L7 | FAILED "adopted by agent X" |
| L9 | Rollback | `… --rollback <journal> --dry-run` rồi `-y` | IP về `.2/.3`, ns đúng |
| L10 | Reserved sẵn | `openstack network agent remove network --dhcp $A2 $NET` → `--dry-run` | ERROR stale reserved; dọn bằng `add network` |
| L11 | Agent chết | `docker stop neutron_dhcp_agent` node 2, chờ > 75 s | ERROR not alive |
| L12 | 1 agent + đo gap | `dhcp_agents_per_network=1`, remove agent 2; L2 lại | WARN single agent; giây `timed out` ≈ `gap_seconds` |
| L13 | H3 | VM subnet isolated: `ip route \| grep 169.254`, `resolv.conf`, `curl -m 3 169.254.169.254/latest/meta-data/` trước/sau; `dhclient -r && dhclient` | trước renew cũ, sau renew mới |
| L14 | Quy tắc IP | aap `.254`, gateway `.254`, pool `.2-.200`, `--exclude 10.x.x.250-10.x.x.254`, /31 | WHY NOT LAST đúng; Neutron nhận IP ngoài pool; /31 **[SL]** |
| L15 | IPv6 trên network dual-stack | subnet v6 bất kỳ | WARN skip, v4 vẫn dời, v6 fixed_ip giữ nguyên |
| L16 | `--verify-cmd` | template ssh; template sai | rc 0 / `applied_api_only` exit 4 |
| L17 | M1/M5 | cred không list_projects; `time` dry-run cloud nhiều port | |

## 15. Traceability

| Finding/QĐ | Mục | Unit test |
|---|---|---|
| C1 | §1.1, §3, §4 | `test_apply_order_update_remove_add_verify`, `test_verify_requires_*` |
| H1/D3 | §5.4 | `test_pick_idempotent_self_ip`, `test_second_run_plans_nothing` |
| H2 | §6 F7-F9 | `test_preflight_refuses_*` |
| H3 | §11 | `test_impact_warning_isolated_subnet_and_dns` |
| H4 | §3, §10 | `test_apply_never_two_agents_same_network_concurrently`, `test_pause_between_ports` |
| M1 / M2 / M3 / M4 / M5 | §6 F2 / F11 / F3 / §8 / F4 | `test_project_403_falls_back_to_ids` / `test_ipv6_subnet_skipped_with_warning_not_error` / `test_network_name_resolved_after_project_filter` / `test_conflict_409_replans_once_then_fails` / `test_ports_queried_per_network` |
| M6 / M7 / M8 | §9 / §7 / §5.1 | `test_rollback_preview_uses_live_current_ip` / `test_rollback_reads_journal_before_connect` / `test_pick_skips_exclude_range` |
| L1 / L2 / L3 / L4 / L5 / L6 | §7 / §5.2 / §9 / §3.2 / §5.1 / §10 | `test_journal_tmp_created_0600` / `test_walkdown_runs_not_addresses` / `test_plan_table_two_ips_same_subnet_two_rows` / `test_skip_line_printed_for_noop` / `test_last_usable_v4_31_is_last` / `test_journal_dir_used_for_rollback_relative_path` |
| D1 / D2 | §5.1 | `test_last_usable_v4_24_is_254`, `test_pick_skips_*` |
| D4 | §9 | `test_plan_table_full_uuid_no_truncation`, `test_preflight_table_ips_as_list`, `test_failed_block_fields`, `test_all_output_single_stream_order` |
| D5-a / D5-b / D5-c | §6 F7 / §1.2, §3.2 P3, §3.4 / §4.1, §6 F10 | `test_preflight_refuses_stale_reserved_port` / `test_add_409_same_agent_treated_as_success`, `test_third_agent_adopts_reserved_port_fails_before_add`, `test_resume_detects_adoption_by_other_agent` / `test_gap_seconds_recorded` |
| D6 | §3.4, §7 | `test_resume_*`, `test_lock_prevents_concurrent_run`, `test_rollback_reverse_order_and_cycles_agent` |
| D7 | §5.1, §6 F11, §17 | `test_ipv6_subnet_skipped_with_warning_not_error` |
| D8 | §12 | `test_rc_*`, `test_connect_called_with_explicit_auth_no_yaml_no_env`, `test_journal_never_contains_password` |
| D9 | §13.1 | `test_rollback_rejects_schema_1_exit_2` |
| §3.1 / §1.3 CAS / §4.2 / F5-F6 | | `test_apply_writes_ip_updated_before_update_call` / `test_apply_uses_if_revision` / `test_verify_cmd_template_and_failure` / `test_preflight_refuses_network_admin_down`, `_routed_network` |

## 16. Trạng thái phê duyệt (20/11)

| # | Điểm | Kết luận |
|---|---|---|
| Q1 | Agent hosting network nhưng không có port DHCP (F8) | **đã duyệt**: WARN, bỏ qua agent đó |
| Q2 | Routed network (segment) | **đã duyệt**: ERROR |
| Q3 | Journal v1 rollback bằng v2 | **bác**: không đọc journal v1 (D9) |
| Q4 | Tên lệnh | **chỉ** `neutron-migrate dhcp-move`; không wrapper `change_dhcp_ip.py` (D9) |

## 18. Thay đổi sau code review (2026-11-20, user chốt)

| # | Thay đổi | Thay cho |
|---|---|---|
| R1 (1B) | `allowed_address_pairs` có CIDR **chứa trọn subnet** (prefixlen ≤ prefixlen subnet, vd `0.0.0.0/0`) → preflight **ERROR** exit 3, nêu port (tên + UUID, device_owner), network, AAP: `AAP <cidr> covers the whole subnet <cidr>; change the port's allowed_address_pairs to specific IPs and rerun`. AAP nhỏ hơn subnet giữ nguyên hành vi range bị chiếm | §5.1 dòng AAP "lớn hơn → range" |
| R2 (2A) | Rerun **tiếp journal dở** khi mọi `network_id` của journal nằm trong selection hiện tại **và** cùng `auth_url` + project cred **và** cùng `--exclude`; network mới (không có trong journal) in INFO, để lần chạy sau. Selection không phủ journal → giữ ERROR xung đột kèm path journal | §3.4 "selection chuẩn hóa bằng selection hiện tại" |
| R3 | Bỏ `--no-resume` | §10 |
| R4 | `--down-timeout` (15 s) cho bước chờ DOWN ở P2; `--agent-timeout` chỉ còn cho P4 (adopt/verify) | §3.2 P2 dùng `--agent-timeout` |
| R5 | `--heartbeat-max-age` (mặc định 75 s) | F9 cố định 75 s |
| R6 | Luôn in bảng PLAN (cả khi 0 port đổi) trước `No IP changes planned` | §5.4 |
| R7 | Ctrl-C trong `--pause` → khối FAILED, exit 4, `apply_incomplete` | — |
| R8 | Rollback entry dừng ở `ip_updated` mà PUT chưa tới Neutron (fixed == ban đầu, device_id của agent, không có `revision_after`) → `restored` **không** cycle agent; preview hiện `(no change)` | §3.2 "rollback luôn remove/add" |
| R9 | P4 timeout sau nhánh 409-on-add → FAILED in lệnh tay remove/add | — |
| R10 | Preflight ERROR khi 2 DHCP agent trùng short hostname | F8 |
| R11 | GET/list thử lại tối đa 3 lần khi 5xx/lỗi kết nối; ghi không bao giờ thử lại | — |
| R12 | SDK `add/remove_dhcp_agent_*` nuốt lỗi HTTP → wrapper tự POST/DELETE + `raise_from_response` | §1.4 |
| R13 (lab BUG-DM1) | Mọi 403 trước apply (vd member list được agent nhưng `GET /networks/<id>/dhcp-agents` bị policy chặn) → ERROR exit 3 `admin credentials required`, không traceback | §6 F1 |
| R14 (lab BUG-DM3) | rc hỏi mật khẩu, tty nhưng stdin EOF / Ctrl-C / để trống → exit 2 `export OS_PASSWORD` | §12 |
| R15 (lab COSM-2) | `DHCP gap ... API-observed` chỉ tính khi remove xảy ra trong lần chạy hiện tại; resume chỉ add/verify → in "not measured", `gap_seconds` = null | §4.1, §9 |
| R16 (lab OBS-DM-6, rerun 25/11) | `GET /agents` trả **rỗng** (member: policy lọc, không 403) → ERROR exit 3 `admin credentials required on the source cloud`, kiểm ngay sau F0 cho apply, dry-run, resume và rollback (thay cho "DHCP agent not found" từng port) | §6 F1 |

## 17. Future — IPv6 (ngoài phạm vi v2, giữ lại kết quả nghiên cứu)

| Điểm | Ghi chú (đã đối chiếu, chưa thiết kế) |
|---|---|
| Chỉ `dhcpv6-stateful` đặt được IP tự chọn | `db/ipam_pluggable_backend.py:324-336`; `common/ipv6_utils.py:27-31` |
| v6 ≠ network address (subnet-router anycast) | `ipam/utils.py:30-33` |
| RFC 2526 anycast dành riêng | loại `net[-128:]` (IID `…ffff:ffff:ffff:ff80-ffff`) mọi prefixlen, thêm `prefix::fdff:ffff:ffff:ff80/121` khi prefixlen==64 → /64 đích `…:ffff:ffff:ffff:ff7f`; reason `rfc2526-anycast` |
| dnsmasq bỏ qua v6 prefix < 64 | `agent/linux/dhcp.py:500-504` |
| OVN (bước 2) bỏ qua DHCP_Options cho SLAAC | `common/ovn/utils.py:584-588` |
