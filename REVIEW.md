# Review `change_dhcp_ip.py` — dời IP port DHCP Neutron

- Ngày: 2026-11-20
- Môi trường đích: OpenStack 2026.1, kolla-ansible, **ML2/OVS + neutron-dhcp-agent (dnsmasq)** — không phải OVN.
- Người review: Fable 5 (high), đối chiếu source neutron `stable/2026.1`, neutron-lib 5.2.0, openstacksdk 4.24.0.
- File được review (bản chụp, không sửa): `change_dhcp_ip.py` ở commit baseline `6e54351` (nhánh `main`)
- Thí nghiệm local (fake conn, không chạm cloud): [review-experiments/](review-experiments/)
- Trạng thái: **review xong, chưa code**. Chờ user chốt thiết kế → viết design md → Opus code trên nhánh mới.

Ký hiệu độ chắc chắn: **[TN]** chứng minh bằng thí nghiệm local · **[SRC]** đọc source/RFC · **[SL]** suy luận, cần lab.

## 1. Kết luận

**Chưa dùng được trên production.** Journal/verify/rollback làm tốt, nhưng:

1. Tool chỉ đổi IP **trong DB Neutron**; dhcp-agent **bỏ qua** update trên port `network:dhcp` → dnsmasq + `ns-xxx` vẫn giữ IP cũ → IP cũ có thể bị cấp cho VM mới → **trùng IP** (C1).
2. **Không idempotent**: chạy lại thì port DHCP nhảy qua lại `.254 ↔ .253` (H1).
3. Quy tắc chọn IP đích hiện tại (IP trống cao nhất **trong allocation pool**) khác yêu cầu mới (IP cuối **subnet**, xem mục 4).

## 2. Findings

### Critical

| # | Dòng | Vấn đề | Kịch bản lỗi | Đề xuất | Chắc chắn |
|---|---|---|---|---|---|
| C1 | 230-232 | dhcp-agent không phản ứng khi đổi IP của chính port DHCP: `port_update_end` (agent/dhcp/agent.py:662-666) return sớm vì `port_requires_dhcp_configuration()` (agent/linux/dhcp.py:65-75) trả False với `device_owner=network:dhcp` (neutron_lib/constants.py:98-101; commit e4bbeee20, LP #1913269, có từ Wallaby). Nhánh `restart` khi đổi IP là code chết. | `-y` xong: DB = .254, namespace + dnsmasq vẫn .2. Tool in APPLIED vì chỉ verify DB. VM mới được cấp .2 → trùng IP với `ns-xxx` (OVS không bật ARP-spoofing cho port `network:*`). Rollback cũng vậy. | Sau mỗi network phải ép agent dựng lại: `openstack network agent remove network --dhcp <agent> <net>` rồi `add network` (port giữ lại qua `reserved_dhcp_port`), hoặc restart `neutron_dhcp_agent`. Tool phải verify cả data-plane, không chỉ DB. | [SRC], chưa lab |

### High

| # | Dòng | Vấn đề | Kịch bản lỗi | Đề xuất | Chắc chắn |
|---|---|---|---|---|---|
| H1 | 155-158, 176-180 | IP hiện tại của chính port DHCP bị tính là "occupied". | Port ở .254: lần 1 → .253, lần 2 → .254, lần 3 → .253 (ping-pong). 2 port ở .254/.253 → .252/.251. | `pick()` nhận `self_ip`; gặp `self_ip` trước IP trống cao hơn → giữ nguyên. | [TN] `exp_idempotent.py` |
| H2 | 151 | Không kiểm agent còn sống, không loại port `device_id=reserved_dhcp_port`. | Agent chết nhưng dnsmasq còn chạy IP cũ → C1 vĩnh viễn; port reserved bị dời vô nghĩa. | Bỏ port reserved; map `device_id` → host agent; yêu cầu agent alive + admin_up. | [SRC] |
| H3 | — | Ảnh hưởng VM đang chạy (kể cả khi agent đã dựng lại): lease giữ server-id = IP cũ, RENEW ở T1 (12h với lease 86400s) bị drop, tới T2 (~21h) mới REBIND. Route metadata `169.254.169.254 via <IP DHCP>` (isolated/force_metadata) và DNS (subnet không có `dns_nameservers` + ≥2 DHCP port) vẫn trỏ IP cũ. | VM: `curl 169.254.169.254` timeout tới 12–21h; cloud-init per-boot lỗi. | Dry-run in số VM port, cờ isolated/force_metadata, lease; chạy ngoài giờ; hướng dẫn `dhclient -r && dhclient`. | [SRC]/[SL] |
| H4 | 214-243 | Không pause/health-check giữa các port cùng network (`dhcp_agents_per_network ≥ 2`). | Mọi dnsmasq của network restart cùng lúc → khoảng không có DHCP server. | Apply tuần tự từng port, `--pause N` + kiểm data-plane trước port kế. | [SRC]/[SL] |

### Medium

| # | Dòng | Vấn đề | Đề xuất | Chắc chắn |
|---|---|---|---|---|
| M1 | 138 | Luôn gọi `identity.projects()` → cred không có list_projects bị 403 ngay ở dry-run. | try/except, fallback hiện project_id. | [TN] |
| M2 | 47-48, 181-182 | Subnet IPv6 SLAAC/stateless thành **issue** → STOP cả run (message lại ghi "skipped"). | Chuyển thành skip có cảnh báo. | [TN] |
| M3 | 120-133 | Resolve tên network trước khi lọc project → `--project A --network web` báo ambiguous dù A chỉ có 1 `web`. | Lọc project trước. | [TN] |
| M4 | 230, 236-241 | Race plan→apply: port khác lấy IP đích → 409, tool dừng, message chỉ có port_id. | Bắt `ConflictException` → tính lại 1 lần. | [TN] |
| M5 | 140 | `conn.network.ports()` tải toàn bộ port của cloud. | `ports(network_id=...)` theo network. | [SRC] |
| M6 | 91-114, 318 | Rollback preview hiện CURRENT IP = `after` của journal cả với port pending/error chưa đổi. | Lấy current từ `get_port` thật. | [TN] |
| M7 | 305-311 | `--rollback` connect cloud trước khi đọc journal → sai path báo lỗi auth. | Đọc/validate journal trước. | [TN] |
| M8 | 64-75 | IP đuôi trên provider VLAN/flat hay là HSRP/VIP vật lý, Neutron không biết. | `--exclude` + cảnh báo network flat/vlan. | [SL] |

### Low

| # | Dòng | Vấn đề | Đề xuất |
|---|---|---|---|
| L1 | 24-29 | `chmod 0600` sau `os.replace` → có cửa sổ quyền theo umask. | `os.open(..., 0o600)` khi tạo tmp. |
| L2 | 68 | Comment "jump over" sai, thực tế giảm từng 1. | sorted list + bisect. |
| L3 | 79-88 | Port có 2 IP cùng subnet chỉ hiện 1 dòng. | Duyệt list, không dict. |
| L4 | 222-225 | Port đã đúng đích → đánh applied im lặng. | In `SKIP (already at target)`. |
| L5 | 59-61 | /31: có thể chọn network address → Neutron trả 400. | Loại network address v4 mọi prefixlen. |
| L6 | 296, 299 | `--journal-dir` bị bỏ qua khi `--rollback`; `-y` không có prompt. | Doc / `parser.error`. |

## 3. Hiển thị console

Vấn đề (đã tái hiện):

| Vấn đề | Ví dụ |
|---|---|
| Cắt cột 30 ký tự → UUID fallback (36) bị cụt | `cccccccc-3333-3333-3333-333333` |
| ERROR 1 dòng dài, `label()` lồng 3 cấp | `network=… (uuid) / subnet=… (uuid) / port=… (uuid): …` |
| `validate()` in raw list-of-dict | `[{'subnet_id': …, 'ip_address': …}]` |
| stdout/stderr lẫn thứ tự khi pipe | ERROR in trước bảng plan |
| `FAILED` chỉ có port_id, không tổng kết | `FAILED: <uuid>: 409 …` |

Thiết kế đã chốt với user:

- Thêm cột **`WHY NOT LAST IP`** ở cuối bảng plan, **chỉ giải thích IP cuối subnet** (không liệt kê mọi IP bị bỏ). Giá trị: `used by port X (device_owner)` · `allowed_address_pair of port X` · `gateway` · `taken by DHCP port Y in this plan` · `-` khi đích = IP cuối.
- Không cắt UUID; mọi output về một stream; journal lưu `last_ip_occupant` (UUID, device_owner).
- Lỗi preflight dạng bảng `NETWORK SUBNET PORT REASON`, IP hiện dạng list.
- `FAILED` nhiều dòng: port i/N, network/subnet/port, old → new, lý do, đã apply / chưa apply, journal + lệnh rollback.

Mẫu (output thật từ `review-experiments/exp_format3.py`, dữ liệu giả):

```
PROJECT    NETWORK   SUBNET    PORT     CURRENT IP     TARGET IP                         WHY NOT LAST IP
project-a  net-a     sub-v4-a  dhcp-01  10.0.0.2       10.0.0.253                        10.0.0.254: used by port vm-web-01 (compute:nova)
project-a  net-a     sub-v4-c  dhcp-01  10.2.0.2       10.2.0.253                        10.2.0.254: allowed_address_pair of port lb-a (compute:nova)
project-a  net-a     sub-v4-d  dhcp-01  10.3.0.254     (no change)                       -
project-a  net-a     sub-v6    dhcp-01  2001:db8:1::2  2001:db8:1:0:ffff:ffff:ffff:fffe  2001:db8:1:0:ffff:ffff:ffff:ffff: used by port vm-web-01 (compute:nova)
project-a  net-a     sub-v4-d  dhcp-02  10.3.0.3       10.3.0.253                        10.3.0.254: used by port dhcp-01 (network:dhcp)
```

```
FAILED at port 2/4  network=net-two-agents (4444...)  subnet=sub2  port=5555...  10.5.0.3 -> 10.5.0.253
  reason      : 409 Conflict: IP address 10.5.0.253 already allocated in subnet 2222...
  applied     : 1 port   dddddddd-2121...  10.5.0.2 -> 10.5.0.254
  not applied : 2 ports  (status pending)
  journal     : ./dhcp-ip-journals/dhcp-ip-<tx>.json      rollback: --rollback <journal> -y
```

## 4. Quy tắc chọn IP đích mới (user chốt)

**IP cuối của subnet (theo CIDR); không đặt được thì lùi xuống IP gần nhất đặt được. Tìm trên toàn CIDR, không giới hạn allocation pool. Áp dụng cả IPv4 và IPv6.**

| | Code hiện tại | Quy tắc mới |
|---|---|---|
| Bắt đầu từ | Đầu cao của allocation pool | IP cuối subnet: v4 = broadcast − 1 (`.254` cho /24); v6 = `net[-1]` |
| Pool `.2–.200` trên /24 | `.200` | `.254` nếu đặt được |
| Port đã ở đích | Bị dời (H1) | Giữ nguyên |

Neutron chấp nhận gì khi admin đặt fixed_ip (đã đối chiếu source):

| Điều kiện | Nguồn | Tool xử lý |
|---|---|---|
| Trong CIDR; v4 ≠ network, ≠ broadcast; v6 ≠ network (subnet-router anycast) | ipam/utils.py:20-33 `check_subnet_ip` | Loại |
| **Không kiểm allocation pool** với IP chỉ định | neutrondb_ipam/driver.py:231-243 | IP ngoài pool hợp lệ, và IPAM tự cấp chỉ bốc trong pool → không bao giờ đụng |
| Neutron **không cấm** fixed_ip = gateway | ipam_backend_mixin.py:460-466 | Tool tự loại gateway |
| v6 SLAAC/stateless: từ chối IP tự chọn | ipam_pluggable_backend.py:324-336 | Chỉ `dhcpv6-stateful`; skip có cảnh báo |
| Policy `fixed_ips:ip_address` = admin/service | conf/policies/port.py:134-160 | Yêu cầu cred admin |
| dnsmasq `--dhcp-range=…,static` cho cả CIDR | agent/linux/dhcp.py:478-500 | Phục vụ được IP ngoài pool |

IP bị coi là "không đặt được":
- network address, v4 broadcast, gateway
- IP của mọi port trên network
- IP trong `allowed_address_pairs` của port khác (VIP keepalived/VRRP; xử lý cả dạng CIDR)
- IP đã dành cho port DHCP khác trong cùng lần chạy

Lùi xuống: sorted list + bisect, nhảy qua cả dãy bị chiếm liên tiếp; đo 2^20 địa chỉ liên tiếp bị chiếm dưới đỉnh /64 mất 565 ms.

## 5. Còn chờ user quyết

| # | Câu hỏi | Đề xuất của reviewer |
|---|---|---|
| Q1 | IPv6: có loại khối anycast dành riêng RFC 2526 (`…:ffff:ffff:ffff:ff80–ffff`, dạng IID không EUI-64) không? Nếu loại, IP đích trên /64 = `…:ffff:ffff:ffff:ff7f`. IANA (RFC 5453) chỉ đăng ký khối `fdff:ffff:ffff:ff80–ffff`, nên `…:ffff:ffff:ffff:ffff` không bị cấm chính thức. | Loại (an toàn, không tốn gì), ghi reason `rfc2526-anycast` |
| Q2 | Có IP cuối subnet để dành cho máy tĩnh / HSRP / VIP **không có port Neutron** không? | Thêm `--exclude <IP/range>` + cảnh báo cho network flat/vlan |
| Q3 | Cách ép dhcp-agent dựng lại sau khi đổi IP (C1): remove/add network khỏi agent (từng agent, từng network) hay restart container? | remove/add từng agent → luôn còn ≥1 dnsmasq; tích hợp vào tool + verify data-plane |

## 6. Test lab trước khi dùng thật

1. Baseline network test có 2 DHCP agent: `openstack port list --network X --device-owner network:dhcp -c ID -c "Fixed IP Addresses" -c device_id`; trên network node: `ip netns exec qdhcp-X ip a`, `ps -ef | grep dnsmasq | grep X`.
2. **C1**: `--dry-run` rồi `-y`, lặp bước 1 → kỳ vọng DB đổi, namespace/dnsmasq không đổi; `grep "reload_allocations" /var/log/kolla/neutron/dhcp-agent.log`.
3. Ép agent: `openstack network agent remove network --dhcp <agent> X` + `add network` (và phương án `docker restart neutron_dhcp_agent`) → IP mới trên tap và `--listen-address`; đo khoảng mất DHCP bằng VM chạy `dhclient -r; dhclient -1 -v` mỗi giây.
4. **H3**: VM trên subnet isolated/force_metadata: `ip route | grep 169.254`, `curl -m 3 169.254.169.254/latest/meta-data/` trước/sau; hạ `dhcp_lease_duration` = 600 để quan sát renew.
5. **Trùng IP**: giữa bước 2 và 3 tạo `openstack port create --network X --fixed-ip ip-address=<IP cũ>`; từ VM `arping -D -I eth0 <IP cũ>` thấy 2 MAC.
6. **H1**: `--dry-run` lần 2 sau apply → phải "No IP changes".
7. **M4**: tạo port chiếm IP đích giữa dry-run và `-y` → 409, journal `apply_incomplete`, rollback dry-run rồi `-y`.
8. `dhcp_agents_per_network=2`: cả 2 port, remove/add lần lượt, luôn còn ≥1 dnsmasq.
9. Dual-stack SLAAC → hiện tại STOP (M2); `dhcpv6-stateful` đổi được.
10. Cred không có identity admin → 403 (M1); đo thời gian `ports()` trên cloud thật (M5).
11. Quy tắc mới: VIP `allowed_address_pairs` ở IP cuối, gateway ở IP cuối, pool ngắn `.2–.200` → đích `.254` được Neutron chấp nhận, subnet /31.

## Nguồn

- neutron stable/2026.1: `agent/dhcp/agent.py:662-726`, `agent/linux/dhcp.py:65-75, 310-365, 478-532, 632-650, 1273-1388, 1592-1720`, `ipam/utils.py:20-75`, `ipam/drivers/neutrondb_ipam/driver.py:138-260`, `db/ipam_backend_mixin.py:405-466`, `db/ipam_pluggable_backend.py:307-345`, `db/agentschedulers_db.py:404-429`, `api/rpc/handlers/dhcp_rpc.py:254-326`, `conf/policies/port.py:134-160`, `plugins/ml2/drivers/openvswitch/agent/ovs_neutron_agent.py:1402-1416`.
- neutron-lib 5.2.0 `constants.py:98-103`.
- https://opendev.org/openstack/neutron/commit/e4bbeee20 — https://bugs.launchpad.net/neutron/+bug/1913269
- RFC 2526, RFC 5453.
