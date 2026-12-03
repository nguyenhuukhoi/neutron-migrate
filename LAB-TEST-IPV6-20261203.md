# Lab IPv6 opt-in — 2026-12-03

Đã chạy code trong working tree trên lab OVS → OVN thật. Sau khi sửa hai vấn đề phát hiện ở
lab, cả bốn cấu hình đã apply/rerun thành công; DHCPv6 và ping giữa hai VM stateful hoạt động.
Không thay cấu hình global, quota hoặc network/VM có sẵn của người dùng.

Các đường dẫn `lab-tests/` trong báo cáo là bằng chứng và script lưu local trong workspace;
log/journal thô không được đưa vào Git. Báo cáo này ghi lại kết quả đã kiểm chứng.

## Môi trường và phạm vi

- Nguồn: `lab-ovsdhcp-1` / `lab-ovsdhcp-2`, Kolla 2026.1, ML2/OVS, hai DHCP agent alive.
- Đích: `lab-ovnsync-1`, Kolla 2026.1, OVN Controller Gateway + Metadata agent alive.
- Chạy bằng Python/SDK của `/opt/neutron-migrate-venv-2f23b40`, `PYTHONPATH=/root/nm6-20261203`.
  Không cài đè phiên bản tool trước đó.
- Tài nguyên riêng: prefix `nm6-20261203-`, physnet1, VLAN 106–109, MTU 1400.
- Hai VM CirrOS trên VLAN 106: nguồn `2001:db8:106::50`, đích `2001:db8:106::60`.
  Một router nguồn riêng cấp RA cho VLAN này; tool không tự migrate router.
- Script thực hiện: `lab-tests/ipv6-live.py`, `ipv6-vms.py`, `ipv6-extra.py`,
  `ipv6-resume.py`, `ipv6-namespaces.py`, `ipv6-probe.sh`.
- Bằng chứng: `lab-tests/evidence-20261203/`.

## Kết quả sau sửa

| Case | Kết quả | Bằng chứng |
|---|---|---|
| Stateful dual-stack, VLAN 106 | PASS: dời cả IPv4/IPv6; rerun không đổi IP | `nm6-20261203-106-dm-*.log` |
| SLAAC dual-stack, VLAN 107 | PASS: dời IPv4, giữ IPv6 EUI-64, báo mode | `nm6-20261203-107-dm-*.log` |
| Stateless IPv6-only, VLAN 108 | PASS: không dời IP tự sinh, không tạo journal apply vô ích | `nm6-20261203-108-dm-*.log` |
| Stateful IPv6-only, VLAN 109 | PASS: dời tới cuối /64 trên hai agent | `nm6-20261203-109-dm-*.log` |
| Không bật cờ | PASS: dry-run giữ nguyên IPv6 ở cả bốn network | `*-default.log` |
| Net-sync bốn cấu hình | PASS: giữ mode/RA, final pool IPv6 `[]`, rerun skip-match | `*-ns-apply.log`, `*-ns-rerun.log` |
| Data plane DHCP agents | PASS: IPv6 của cả tám namespace khớp fixed IP API | `namespaces.log` |
| VM nguồn ↔ VM đích | PASS: ping IPv6 3/3 gói mỗi chiều, 0% loss | `vm-dhcp6-isolated.log` |
| DHCPv6 stateful nguồn | PASS: ADV/REPLY6 cấp `2001:db8:106::50`, lifetime 86400 | `vm-dhcp6-isolated.log` |
| DHCPv6 stateful OVN đích | PASS: ADV/REPLY6 cấp `2001:db8:106::60`, lifetime 4294967295 | `vm-dhcp6-isolated.log` |
| Port tự cấp IP stateful ở đích | PASS: bị từ chối khi pool rỗng, cả VLAN 106/109 | `allocation-probe.log` |
| Port SLAAC/stateless ở đích | PASS: EUI-64 vẫn được cấp dù pool rỗng, đúng cảnh báo | `allocation-probe.log` |
| Ngắt sau PUT bootstrap pool | PASS: exit 4; thiếu cờ khi rerun exit 3; đúng cờ resume exit 0 | `resume-*.log` |

DHCP agent cycle stateful dual-stack đo từ API khoảng **6.8 s/agent**. Namespace đối chiếu sau
apply xác nhận địa chỉ mới thực sự có trên interface, không chỉ đổi DB.

## Hai vấn đề phát hiện và sửa

### V6-1: POST allocation_pools=[] sinh pool mặc định

Lần apply đầu tạo IPv6 subnet với pool `[]`, nhưng Neutron IPAM
`NeutronDbSubnet.create_from_subnet_request` xử lý danh sách rỗng như không truyền pool.
Cloud đích trả về `2001:db8:106::2` đến cuối /64. Verify phát hiện sai pool và exit 4;
không báo success giả. SDK có gửi `[]`, nên đây không phải lỗi bỏ field khi serialize.

PUT pool rỗng trực tiếp cũng trả 409 khi OVN chưa cấp IP metadata trên subnet đó.
Cách sửa: chọn một IP bootstrap không trùng fixed IP/AAP/gateway/exclude, tạo subnet với pool
một IP đó; PUT singleton để khởi tạo metadata rồi PUT `[]`. Cả stateful, SLAAC và stateless
đều đã chạy thành công trên lab. Resume được kiểm tra bằng ngắt sau PUT thứ nhất.
FakeCloud và regression tests đã được bổ sung theo hành vi này.

Lưu ý: metadata port có thể giữ IPv6 (`::4` ở stateful, EUI-64 ở auto-addressing).
Kết luận trước đó “không có IP metadata IPv6” đã được sửa trong tài liệu và thông báo.

### V6-2: DHCP agent chưa bổ sung IPv6 vào port sau tạo subnet

Network 106 ở lần chuẩn bị đầu được tạo IPv4 trước rồi IPv6. Hai port DHCP đang ACTIVE nhưng
chưa có fixed IPv6 khi lập plan. Sau agent cycle, IPv6 mới xuất hiện, nên lần chạy kế tiếp vẫn
còn IPv6 cần dời. Rollback journal cũ từ chối đúng vì fixed_ips thay đổi ngoài snapshot.

Đã thêm preflight ERROR nếu port DHCP còn thiếu địa chỉ của subnet IPv6 stateful được chọn.
Không tự bỏ qua subnet rồi báo apply hoàn tất. Tài nguyên test đầu tiên đã được dọn và dựng lại;
lần test sau chờ cả hai agent có đủ IPv4/IPv6 mới bắt đầu.
Journal lỗi ban đầu được lưu nguyên trong `initial/`, không sửa thành trạng thái thành công.

## Giới hạn kiểm chứng

- SLAAC/stateless đã được bổ sung kiểm chứng trong guest ở lượt tiếp theo bên dưới.
- Guest stateful đã nhận RA từ router nguồn riêng và DHCPv6 từ đúng cloud, ping qua shared L2.
  Không kiểm chứng migrate router, Internet IPv6, metadata HTTP trong guest hoặc mọi tổ hợp HA.
- DNS đích trên subnet test VLAN 106 không khai báo nameserver: VM thấy `127.0.0.53`, đúng
  warning đã có; đây không phải kiểm chứng DNS thành công. Cần cấu hình DNS trước migration thật.
- Hai lần probe ban đầu dùng thêm một dhcpcd khi daemon cũ còn giữ socket, gây timeout.
  Đã dừng daemon **chỉ trên hai VM test** rồi chạy probe riêng; log cuối có ADV/REPLY6 rõ ràng.
- Unit regression sau sửa: **199 passed**, 3 cảnh báo deprecation SDK.

## Bổ sung guest SLAAC/stateless — cùng ngày 2026-12-03

Đã boot **4 VM CirrOS**: mỗi mode một VM nguồn OVS và một VM đích OVN.
Tài nguyên riêng mang prefix `nm6g-20261203-`, VLAN 107 (SLAAC) và 108 (stateless),
MTU 1400. Cả hai network có IPv4 để SSH quản trị; các kiểm tra địa chỉ, route, RA và ping
dưới đây dùng IPv6. Không gán IPv6 tĩnh trong guest hoặc chỉ định IPv6 khi tạo port.

Chạy lại `dhcp-move` và `net-sync --include-ipv6`: apply và dry-run rerun đều exit 0,
pool IPv6 đích cuối cùng `[]`. Luồng apply dùng bản lab trước; đối chiếu với working tree
chỉ khác ba file về thông báo/hiển thị, không khác logic xử lý. Bản working tree mới nhất
được đưa vào `/root/nm6g-20261203` để rollback. Không sửa production code trong lượt này.

| Kiểm tra trong guest | SLAAC nguồn/đích | Stateless nguồn/đích |
|---|---|---|
| IPv6 tự sinh khớp fixed IP Neutron, prefix /64 | PASS / PASS | PASS / PASS |
| Default route qua router link-local | PASS / PASS | PASS / PASS |
| RA prefix có cờ L+A | PASS / PASS | PASS / PASS |
| RA M/O | Không M/O | O, không M |
| DNS IPv6 `2606:4700:4700::1111` | Qua RA/RDNSS | Qua DHCPv6 Information Request/REPLY |
| DNS xuất hiện trong `/etc/resolv.conf` | PASS / PASS | PASS / PASS |
| Ping IPv6 nguồn → đích và đích → nguồn | 3/3 mỗi chiều, 0% loss | 3/3 mỗi chiều, 0% loss |

Stateless REPLY không chứa IA_NA/address lease; địa chỉ đến từ SLAAC. Nguồn trả DHCPv6 từ
`fe80::f816:3eff:fe07:84`, đích trả từ `fe80::f816:3eff:fef8:40b0`.
Hai router nguồn tạo riêng cung cấp RA trên shared L2 cho cả hai cloud; net-sync không migrate router.
Probe `dhcpcd -6 -T` được chạy sau khi dừng daemon cũ **chỉ trên VM test**.

Bằng chứng: `lab-tests/evidence-guests-20261203/guest-inspect.log`
và `lab-tests/evidence-guests-20261203/guest-protocol.log`.
Các assertion kiểm tra cả bốn lượt ping, bốn resolver trong guest, bốn RA autonomous prefix,
hai RDNSS và hai DHCPv6 reply không IA_NA đều PASS.

Phạm vi DNS là nhận đúng cấu hình và giao thức cấp DNS trong guest; không kiểm tra truy vấn
DNS công cộng/Internet IPv6. Lượt bổ sung dùng dual-stack để quản trị, không phải guest IPv6-only.

Cleanup lượt bổ sung đã xác minh: xóa 4 VM, 2 router và mọi port/network/subnet test;
cả 4 journal `rolled_back`. Nguồn giữ nguyên 5 network và 3 VM ACTIVE; đích giữ nguyên
2 network, không có VM; mọi agent alive. Xem
`lab-tests/evidence-guests-20261203/post-cleanup.log`.

## Dọn lab

Đã rollback và xác minh cleanup thành công (`post-cleanup.log`):

- Cả 8 journal của lượt test cuối ở trạng thái `rolled_back`.
- Đã xóa VM, router, port, subnet và network tạo riêng cho lượt test ở cả hai cloud.
- Nguồn giữ nguyên 5 network và 3 VM cũ, cả 3 VM ACTIVE; đích giữ nguyên 2 network và không có VM.
- Tất cả agent ở cả hai cloud đều alive; không còn tài nguyên mang prefix `nm6-20261203-`.

Log và journal nằm trong `lab-tests/evidence-20261203/`.
Bản code test và bằng chứng trên controller nguồn được giữ tại `/root/nm6-20261203`;
không thay thế package đã cài trước đó.
