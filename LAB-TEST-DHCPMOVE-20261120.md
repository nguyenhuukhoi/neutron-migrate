# LAB TEST `dhcp-move` — 2026-11-20

| Mục | Giá trị |
|---|---|
| Tool | `neutron-migrate 2.0.0`, nhánh `feature/v2-agent-resync`, commit **`bed1eba`** (git archive → `/opt/neutron-migrate-venv` trên lab-ovsdhcp-1, openstacksdk 4.24.0, PyYAML 6.0.3, Python 3.12.3) |
| Cloud nguồn | kolla-ansible 22.2.0 / OpenStack 2026.1, ML2/OVS + neutron-dhcp-agent, `dhcp_agents_per_network = 2`; lab-ovsdhcp-1 `203.0.113.211` (control+network, agent `c5831ba1…`), lab-ovsdhcp-2 `203.0.113.213` (compute+network, agent `8ea7565f…`) |
| Network test | `vlan100-net` `7ac1c886-8cf6-4bfa-9d39-5c8bb5a096ac`, subnet `vlan100-subnet` `2a10f870-…` `10.100.0.0/24` gw `.1` pool `.2-.200`; VM `l2test-src` `10.100.0.50` (MAC `fa:16:3e:13:b9:0d`, trên node 2) |
| Chạy từ | `/root/nm-lab` trên lab-ovsdhcp-1; `. /root/nm-env.sh` đặt `$NM=/opt/neutron-migrate-venv/bin/neutron-migrate`, `$SRC=/opt/ovsdhcp/admin-openrc.sh`, `$O=/opt/ovsdhcp/osc-venv/bin/openstack`, `$NET/$SUB/$A1/$A2` |
| Helper (repo `lab-tests/`) | `dhcp-probe.py` (gửi DISCOVER mỗi 1 s với MAC của VM từ trong netns `qdhcp-`, ghi server nào trả lời), `dhcp-watch.sh` (mỗi 0,5 s: IP trong netns + container dnsmasq + socket :53), `observers.sh` (bật/tắt 2 cái trên ở 2 node + vòng `dhcpcd -T` trong VM), `kill-on.py` (SIGKILL/SIGINT đúng lúc thấy dòng output) |
| Bằng chứng | `lab-tests/evidence-20261120/` (log apply/rollback, log watch/probe/VM, 8 journal dhcp-move) |

Kết quả: **21 case (L0–L17, L1b, R7, 1B): 19 PASS, 1 FAIL (L17 phần credential không admin → BUG-DM1), 1 SKIPPED (L8: lab chỉ có 2 agent)**. Bug tìm thấy: 1 Medium, 1 Low, 2 cosmetic (mục 3). Năm rủi ro chính (a)–(f) của kế hoạch đều có bằng chứng: (a) L2, (b) L6/L7, (c) L9, (e) 1B, (f) L3.

## 1. Đo DHCP gap theo từng agent (bằng chứng (a))

Ba thước đo cho mỗi lần cycle một agent:

- **tool**: `gap_seconds` trong journal (`removed_at` → port ACTIVE theo API).
- **watch** (`dhcp-watch.sh` trên chính node, độ phân giải 0,5 s): từ lúc socket :53 của dnsmasq biến mất tới lúc dnsmasq nghe trên IP mới.
- **probe** (`dhcp-probe.py` từ netns của node *kia*, 1 s/lần): từ OFFER cuối cùng với IP cũ tới OFFER đầu tiên với IP mới.

| Case | Agent | tool | watch (netns/dnsmasq) | probe (DHCP client) | VM `l2test-src` (`dhcpcd -T`) |
|---|---|---|---|---|---|
| L2 apply | lab-ovsdhcp-1 `.2→.254` | 5,0 s | 19:32:38.13 mất → 19:32:44.96 nghe `.254:53` = **6,8 s** | OFFER `.2` cuối 19:32:36.57, OFFER `.254` đầu 19:32:45.57 = **≤ 9 s** | luôn có trả lời (server `.3` rồi `.254`), 0 `NO-ANSWER` |
| L2 apply | lab-ovsdhcp-2 `.3→.253` | 6,9 s | 19:32:53.82 → 19:33:00.16 = **6,3 s** | (probe node 1 mù sau khi netns của nó bị dựng lại, xem ghi chú) | server `.254` rồi `.253` lúc 12:33:03 |
| L9 rollback | lab-ovsdhcp-2 `.253→.3` | 6,9 s | 19:36:15.96 → 19:36:22.27 = **6,3 s** | `.253` cuối 19:36:15.52, `.3` đầu 19:36:22.52 = **≤ 7 s** | 0 `NO-ANSWER` |
| L9 rollback | lab-ovsdhcp-1 `.254→.2` | 6,8 s | 19:36:29.37 → 19:36:36.21 = **6,8 s** | — | 0 `NO-ANSWER` |
| L12 1 agent | lab-ovsdhcp-1 `.2→.254` | 7,0 s | 19:54:13.09 → 19:54:19.88 = **6,8 s** | probe cùng node: NO-OFFER 19:54:17.5–19.5, OFFER `.254` đầu 19:54:20.47 (≤ 8,5 s) | `timed out` 12:54:09, lần thành công kế 12:54:23 (`dhcpcd -T -t 1` treo ~14 s) |

Kết luận: **gap data-plane mỗi agent ≈ 6,3–6,8 s** (dnsmasq mất socket → nghe trên IP mới), client DHCP thấy **7–9 s** (độ phân giải 1 s). Số `API-observed` của tool (5–7 s) sát thực tế, chênh ≤ 2 s. Với 2 agent, VM không bao giờ mất DHCP (agent còn lại trả lời); với 1 agent mất DHCP ≈ 7–9 s.

Ghi chú probe: khi netns bị xóa, probe trong netns đó chết (Errno 100) và được dựng lại khi netns quay lại; lần dựng lại ngay lúc tap chưa có IPv4 thì probe bind nguồn rỗng → gói đi với src `169.254.169.254` và bị node kia bỏ (martian), nên probe node 2 không thấy agent 1 sau khi tự dựng lại. Watch + VM loop vẫn đủ chứng cứ.

## 2. Từng case

### L0 — Baseline (PASS)

```
$O port list --network $NET --device-owner network:dhcp --long -c ID -c "Fixed IP Addresses" -c device_id -c Status
$O network agent list --network $NET -c ID -c Host -c Alive
ssh <node> "ip netns exec qdhcp-$NET ip -br a; docker ps --format '{{.Names}}' | grep qdhcp-$NET; ip netns exec qdhcp-$NET ss -lunp | grep :53"
```

- Port `1645beea…` `10.100.0.2` ACTIVE (node 1), `0e8c6933…` `10.100.0.3` ACTIVE (node 2); cả 2 agent `:-)` hosting.
- Node 1: `tap1645beea-db 10.100.0.2/24 169.254.169.254/32`; node 2: `tap0e8c6933-f8 169.254.169.254/32 10.100.0.3/24`.
- Kolla 2026.1: dnsmasq chạy trong container con `neutron_dhcp_agent_dnsmasq_qdhcp-<net>` (+ `..._haproxy_...`); `dhcp-range=...,10.100.0.0,static,...,86400s`; dnsmasq nghe `10.100.0.2:53` (node 1) / `10.100.0.3:53` (node 2), DHCP `0.0.0.0:67` (bind-interfaces). `dhcp_agent.ini`: `enable_isolated_metadata = true`, `force_metadata = true`, `dnsmasq_dns_servers = 1.1.1.1,8.8.8.8,8.8.4.4`.

### L1 — Dry-run + IMPACT (PASS)

```
$NM dhcp-move --src-rc $SRC --network vlan100-net --dry-run
```

```
PLAN
admin  vlan100-net  vlan100-subnet  1645beea-…  lab-ovsdhcp-1  10.100.0.2  10.100.0.254  -
admin  vlan100-net  vlan100-subnet  0e8c6933-…  lab-ovsdhcp-2  10.100.0.3  10.100.0.253  10.100.0.254: taken by DHCP port 1645beea-… in this plan
PLAN: 2 ports to change, 0 skipped, 1 warnings
WARN   vlan100-net  -  -  provider vlan network: physical devices may use the top addresses; consider --exclude
IMPACT vlan100-net/vlan100-subnet: 1 VM ports; subnet isolated -> metadata route (169.254.169.254 via DHCP IP) ...; no dns_nameservers and 2 DHCP ports -> VMs use DHCP IPs as DNS; ... T1 = lease/2, default 86400 s => up to 12 h ...
DRY-RUN: nothing changed.
exit=0
```

### L1b — rc hỏi mật khẩu (PASS, kèm 1 bug Low)

```
cp /opt/ovsdhcp/admin-openrc.sh /tmp/rc-prompt.sh
sed -i 's/^export OS_PASSWORD=.*/read -sr OS_PASSWORD_INPUT; export OS_PASSWORD=$OS_PASSWORD_INPUT/' /tmp/rc-prompt.sh
$NM dhcp-move --src-rc /tmp/rc-prompt.sh --network vlan100-net --dry-run </dev/null      # shell KHÔNG có OS_PASSWORD
```

→ `ERROR: rc file /tmp/rc-prompt.sh prompts for password; export OS_PASSWORD`, `exit=2`. (Lần đầu chạy trong shell đã `source admin-openrc.sh` thì dry-run thành công — đúng mô tả README "exported OS_PASSWORD is used".)

Giả lập tty: `printf "wrongpass\n" | script -qec "$NM dhcp-move --src-rc /tmp/rc-prompt.sh ... --dry-run" /dev/null` → in `OS_PASSWORD for /tmp/rc-prompt.sh:` (nhánh getpass đã chạy) nhưng vì pty đóng ngay → `EOFError` traceback, `exit=1` (**BUG-DM3**, Low). Tương tác thật không mô phỏng được ở phiên không tty.

### L2 — Apply 2 agent + data plane (PASS)

```
bash /root/observers.sh start L2
$NM dhcp-move --src-rc $SRC --network vlan100-net --pause 10 -y
```

```
journal: ./journals/dhcp-move-8589c0b1-2f65-46fb-a49b-f1787e10d148.json
[1/2] ... port=1645beea-… agent=lab-ovsdhcp-1
  P1 fixed_ips 10.100.0.2 -> 10.100.0.254  rev 4->5
  P2 removed from agent lab-ovsdhcp-1; port reserved_dhcp_port, DOWN after 2.2s
  P3 added to agent lab-ovsdhcp-1
  P4 ACTIVE after 2.7s (DHCP gap on lab-ovsdhcp-1: 5.0s API-observed)
  pause 10s
[2/2] ... port=0e8c6933-… agent=lab-ovsdhcp-2
  P1 fixed_ips 10.100.0.3 -> 10.100.0.253  rev 4->5
  P2 removed ...; DOWN after 2.2s
  P3 added to agent lab-ovsdhcp-2
  P4 ACTIVE after 4.6s (DHCP gap on lab-ovsdhcp-2: 6.9s API-observed)
APPLIED: 2 ports   exit=0   (real 0m26.270s)
```

Data plane sau apply (bằng chứng (a)):

| Kiểm | Node 1 | Node 2 |
|---|---|---|
| `ip netns exec qdhcp-$NET ip -br -4 a` | `tap1645beea-db 169.254.169.254/32 10.100.0.254/24` | `tap0e8c6933-f8 169.254.169.254/32 10.100.0.253/24` |
| `ss -lunp` trong netns | dnsmasq `10.100.0.254:53`, `0.0.0.0:67` | dnsmasq `10.100.0.253:53`, `0.0.0.0:67` |
| watch log | `ns=[NONE] dnsmasq_ctr=0` 19:32:38.1 → `listen53=[10.100.0.254:53]` 19:32:44.96 | 19:32:53.8 → `listen53=[10.100.0.253:53]` 19:33:00.16 |
| dnsmasq `opts` | `classless-static-route,169.254.169.254/32,10.100.0.254,...` | `...,10.100.0.253,...` |

IP cũ không còn ai trả lời, IP mới có (từ VM `l2test-src`, `sudo arping`/`ping`):

```
sudo arping -D -I eth0 -c 2 -w 2 10.100.0.2    -> Received 0 response(s)
sudo arping -D -I eth0 -c 2 -w 2 10.100.0.3    -> Received 0 response(s)
sudo arping -D -I eth0 -c 2 -w 2 10.100.0.254  -> Received 1 response(s)
sudo arping -I eth0 -c 2 -w 2 10.100.0.253     -> Unicast reply from 10.100.0.253 [fa:16:3e:f8:d8:16] (x2)   # arping -D cùng host trả 0, arping thường + ping 2/2 OK
ip netns exec qdhcp-$NET arping -c 2 -w 2 10.100.0.3 (từ node 1) -> Received 0 response(s)
```

VM loop (`L2-vm-dhcp-loop.log`): server `.3` → `.254` (12:32:52) → `.253` (12:33:03) → `.254`; **0 dòng NO-ANSWER/timed out**. Probe node 2: 19:32:37.57 chỉ còn `.3`; 19:32:45.57 có `.254` + `.3`.

Journal: `status: applied`, 2 entry `apply.step: applied`, `gap_seconds` 5.0 / 6.9, `revision_before/after` 4/5, `history` 4 bước mỗi port.

### L3 — Idempotent (PASS)

```
$NM dhcp-move --src-rc $SRC --network vlan100-net --dry-run
```

```
admin  vlan100-net  vlan100-subnet  1645beea-…  lab-ovsdhcp-1  10.100.0.254  (no change)  -
admin  vlan100-net  vlan100-subnet  0e8c6933-…  lab-ovsdhcp-2  10.100.0.253  (no change)  10.100.0.254: used by port 1645beea-… (network:dhcp)
PLAN: 0 ports to change, 2 skipped, 1 warnings
No IP changes planned (every DHCP port is already at its target).   exit=0
```

(R6: bảng PLAN vẫn in khi 0 port đổi.)

### L4 — IP cũ không còn ai giữ (PASS)

```
$O port create --network $NET --fixed-ip subnet=$SUB,ip-address=10.100.0.2 p-old     -> id 38e4deaf-…, status DOWN (Neutron cấp được .2)
(VM) sudo arping -D -I eth0 -c 3 -w 3 10.100.0.2  -> Received 0 response(s)
(node 1 netns) arping -c 3 -w 3 10.100.0.2        -> Received 0 response(s)
$O port delete p-old
```

Không MAC nào trả lời `.2` (dnsmasq cũ đã dừng); `.2` cấp lại được cho port mới.

### L5 — 409 replan (PASS, kèm cosmetic)

Cách tạo race xác định: apply với `--pause 40`, trong lúc pause tạo port chiếm đúng TARGET đã lên kế hoạch của port 2.

```
$NM dhcp-move --src-rc $SRC --network vlan100-net --pause 40 -y &        # (từ trạng thái .2/.3)
# khi thấy "pause 40s":
$O port create --network $NET --fixed-ip subnet=$SUB,ip-address=10.100.0.253 p-steal    -> 69db534e-…
```

```
[2/2] ... port=0e8c6933-… agent=lab-ovsdhcp-2
  CONFLICT ConflictException: ConflictException: 409: Client Error for url: .../ports/0e8c6933-…, IP address 10.100.0.253 already allocated in subnet 2a10f870-…: replanning once
  REPLAN 10.100.0.3 -> 10.100.0.253  =>  10.100.0.3 -> 10.100.0.252
  P1 fixed_ips 10.100.0.3 -> 10.100.0.252  rev 14->15
  P2 ... P3 ... P4 ACTIVE after 4.5s (DHCP gap on lab-ovsdhcp-2: 6.8s API-observed)
APPLIED: 2 ports   exit=0
```

Port list sau: DHCP `.254`/`.252`, `p-steal .253`. Dọn: rollback journal `8415cc67…` (ROLLED BACK, về `.3`/`.2`) + `port delete p-steal`. Chuỗi lỗi lặp "ConflictException: ConflictException:" (**COSM-1**).

### L6 — Crash ngay sau P1 + resume (PASS, bằng chứng (b))

```
python3 /root/kill-on.py "P1 fixed_ips" -- $NM dhcp-move --src-rc $SRC --network vlan100-net -y
```

```
  P1 fixed_ips 10.100.0.2 -> 10.100.0.254  rev 24->25
KILLED SIGKILL at 19:39:42.027 after line:   P1 fixed_ips ...      command rc=-9
```

Trạng thái sau kill: journal `in_progress`, port 1 `apply.step=ip_updated`, `revision_after=None`; DB `1645beea… 10.100.0.254 ACTIVE` nhưng netns node 1 **vẫn** `10.100.0.2/24` (đúng cửa sổ nguy hiểm §3.3); `journals/.lock` 7 byte còn lại.

```
$NM dhcp-move --src-rc $SRC --network vlan100-net -y         # đúng lệnh cũ
```

```
RESUMING journal ./journals/dhcp-move-2da54093-… (status in_progress, created 2026-11-20T12:39:41.450Z)
RESUME PLAN ... 1645beea-… 10.100.0.254 (no change) ip_updated / 0e8c6933-… 10.100.0.3 10.100.0.253 pending
[1/2] ... P2 removed ... DOWN after 2.2s / P3 added / P4 ACTIVE after 4.5s (gap 6.8s)
[2/2] ... P1 ... P2 ... P3 ... P4 ACTIVE after 4.5s (gap 6.8s)
APPLIED: 2 ports   exit=0
```

Lock cũ (PID chết) được tự bỏ qua. Dọn: rollback journal `2da54093…` → ROLLED BACK.

### L7 — Crash sau P2 + auto-add (PASS, bằng chứng (b))

```
python3 /root/kill-on.py "P2 removed" -- $NM dhcp-move --src-rc $SRC --network vlan100-net -y
```

```
  P1 fixed_ips 10.100.0.2 -> 10.100.0.254  rev 34->35
  P2 removed from agent lab-ovsdhcp-1; port reserved_dhcp_port, DOWN after 2.2s
KILLED SIGKILL at 19:40:50.313 ...
```

Sau kill: journal port 1 `step=removed, removed_at 12:40:48.150Z`; port `1645beea… 10.100.0.254 DOWN`; hosting chỉ `lab-ovsdhcp-2`.

```
$O port create --network $NET p-trigger          # kích auto-schedule (dhcp_agents_per_network=2)
sleep 12; $O network agent list --network $NET   -> lab-ovsdhcp-2, lab-ovsdhcp-1 ; port 1645beea… ACTIVE
$NM dhcp-move --src-rc $SRC --network vlan100-net -y
```

```
RESUMING journal ./journals/dhcp-move-28fcf7ba-… (status in_progress ...)
[1/2] ... agent=lab-ovsdhcp-1
  P4 ACTIVE after 0.1s (DHCP gap on lab-ovsdhcp-1: 27.5s API-observed)     # adopt lại nhờ scheduler, tool chỉ verify
[2/2] ... P1 .3 -> .253 ... P4 ACTIVE after 4.5s (gap 6.8s)
APPLIED: 2 ports   exit=0
```

### R7 (bổ sung) — Ctrl-C trong `--pause` (PASS)

```
python3 /root/kill-on.py --int "pause 20s" -- $NM dhcp-move --src-rc $SRC --rollback journals/dhcp-move-28fcf7ba-….json --pause 20 -y
```

```
[1/2] ... P1 10.100.0.253 -> 10.100.0.3 ... P4 ACTIVE after 2.4s (gap 4.7s)
  pause 20s
KILLED SIGINT at 19:41:54.878
FAILED at rb port 2/2  network=vlan100-net ... port=1645beea-… agent=lab-ovsdhcp-1
  step         : pending
  reason       : interrupted (Ctrl-C) during --pause, before this port started
  restored     : 1 port   0e8c6933-…  lab-ovsdhcp-2  10.100.0.253 -> 10.100.0.3  (ACTIVE)
  continue     : neutron-migrate dhcp-move --src-rc ... --rollback journals/dhcp-move-28fcf7ba-….json -y
ERROR: rollback incomplete; ...   command rc=5      journal status: rollback_incomplete
```

Chạy lại lệnh `--rollback ... -y` → `[1/2] ... already restored`, `[2/2] P1 .254 -> .2 ... P4 ACTIVE`, `ROLLED BACK: 2 ports`, exit 0. Dọn `p-trigger`.

### L8 — Agent thứ 3 (SKIPPED)

Lab chỉ có 2 DHCP agent; không dựng thêm node. Nhánh "adopted by agent X" chưa chạy thật.

### L9 — Rollback + data plane (PASS, bằng chứng (c))

```
bash /root/observers.sh start L9
$NM dhcp-move --src-rc $SRC --rollback journals/dhcp-move-8589c0b1-….json --dry-run
```

```
ROLLBACK PLAN
admin  vlan100-net  vlan100-subnet  0e8c6933-…  lab-ovsdhcp-2  10.100.0.253  10.100.0.3  applied/-
admin  vlan100-net  vlan100-subnet  1645beea-…  lab-ovsdhcp-1  10.100.0.254  10.100.0.2  applied/-
DRY-RUN: nothing changed.   exit=0
```

```
$NM dhcp-move --src-rc $SRC --rollback journals/dhcp-move-8589c0b1-….json -y
```

```
[1/2] ... agent=lab-ovsdhcp-2   P1 10.100.0.253 -> 10.100.0.3 rev 9->10 / P2 DOWN after 2.2s / P3 / P4 ACTIVE after 4.6s (gap 6.9s)
  pause 5s
[2/2] ... agent=lab-ovsdhcp-1   P1 10.100.0.254 -> 10.100.0.2 rev 9->10 / P2 / P3 / P4 ACTIVE after 4.5s (gap 6.8s)
ROLLED BACK: 2 ports   exit=0   (19:36:13 → 19:36:35)
```

Journal `status: rolled_back`, 2 entry `rollback.step: restored` (gap 6.9 / 6.8). Data plane: watch node 2 `listen53=[10.100.0.3:53]` 19:36:22.27, node 1 `ns=[tap1645beea-db 10.100.0.2/24 …] listen53=[10.100.0.2:53]` 19:36:36.21; probe node 1 thấy `.253`→`.3`; VM loop server `.253`/`.254` → `.3`/`.2`, 0 NO-ANSWER. Port list `.3`/`.2` ACTIVE. Rollback cũng được dùng thêm 5 lần nữa để dọn các case L5/L6/L7/L16/L12 (đều `ROLLED BACK`).

### L10 — Reserved sẵn (PASS)

```
$O network agent remove network --dhcp $A2 $NET      # port 0e8c6933… .3 -> device_id reserved_dhcp_port, DOWN
$NM dhcp-move --src-rc $SRC --network vlan100-net --dry-run
```

```
ERROR  vlan100-net  -  0e8c6933-…  port is reserved_dhcp_port (IPs 10.100.0.3): an agent was removed from this network earlier; re-add it (openstack network agent add network --dhcp <agent> 7ac1c886-…) before running
WARN   vlan100-net  -  -           single DHCP agent: DHCP gap while it is removed/added (measured as gap_seconds)
ERROR: preflight found errors; nothing changed    exit=3
```

Dọn: `$O network agent add network --dhcp $A2 $NET` → port ACTIVE lại.

### L11 — Agent chết (PASS, kèm bẫy kolla)

`docker stop neutron_dhcp_agent` **không dùng được**: kolla 2026.1 chạy container qua unit systemd `kolla-neutron_dhcp_agent-container.service` (`docker start -a`), container bị kéo dậy lại sau ~30 s nên heartbeat vẫn mới (2 lần thử agent vẫn alive sau 80 s). Cách đúng:

```
ssh 203.0.113.213 "systemctl stop kolla-neutron_dhcp_agent-container.service"     # stopped 12:47:42 UTC
# poll: alive=True tới 12:48:17, alive=False từ 12:48:29 (last_heartbeat_at 12:47:16 → agent_down_time 75 s)
$NM dhcp-move --src-rc $SRC --network vlan100-net --dry-run
```

```
ERROR  vlan100-net  -  0e8c6933-…  DHCP agent on lab-ovsdhcp-2 is not alive
exit=3
```

`--heartbeat-max-age 30` cùng kết quả (alive=False bắt trước). `systemctl start ...` → alive lại sau 26 s, netns node 2 `10.100.0.3/24` nguyên vẹn.

### L12 — 1 agent + đo gap (PASS)

```
sed -i 's/^dhcp_agents_per_network = 2/dhcp_agents_per_network = 1/' /etc/kolla/neutron-server/neutron.conf
systemctl restart kolla-neutron_server-container.service       # API trở lại sau ~3 s; container thấy = 1
$O network agent remove network --dhcp $A2 $NET
$O port delete 0e8c6933-f8ec-4446-bd34-9db5b209cef8            # port reserved của agent 2 (nếu để lại, preflight ERROR như L10)
DHCPCD_T=1 LOOP_SLEEP=0.3 bash /root/observers.sh start L12
$NM dhcp-move --src-rc $SRC --network vlan100-net -y
```

```
WARN   vlan100-net  -  -  single DHCP agent: DHCP gap while it is removed/added (measured as gap_seconds)
[1/1] ... agent=lab-ovsdhcp-1  P1 .2 -> .254 rev 54->55 / P2 DOWN after 2.2s / P3 / P4 ACTIVE after 4.6s (DHCP gap on lab-ovsdhcp-1: 7.0s API-observed)
APPLIED: 1 ports   exit=0
```

Gap: watch 6,8 s (19:54:13.09 → 19:54:19.88); probe cùng node NO-OFFER 19:54:17.5–19.5, OFFER `.254` 19:54:20.47; VM: `timed out` 12:54:09, lần kế có trả lời 12:54:23 (server `.254`). Dọn: rollback journal `285c6664…` (ROLLED BACK), trả `dhcp_agents_per_network = 2` + restart, `agent add network --dhcp $A2 $NET` → agent 2 tạo port **mới** `65cf5936-…` `10.100.0.3` (netns node 2 `tap65cf5936-17 10.100.0.3/24`).

### L13 — H3 metadata/DNS/lease (PASS)

Trước L2 (trong VM): `ip route | grep 169.254` → `169.254.169.254 via 10.100.0.3`; `resolv.conf` `nameserver 10.100.0.2 / 10.100.0.3`; `curl -s -m 3 http://169.254.169.254/latest/meta-data/` → `ami-id…` rc 0.

Ngay sau L2 (chưa renew): route vẫn `via 10.100.0.3`, resolv `.2/.3`, **curl vẫn rc 0** — vì ARP cache của VM còn giữ `.3 → fa:16:3e:f8:d8:16` và MAC đó chính là tap mới (`.253`) nên haproxy metadata trong netns vẫn trả lời; hết ARP cache thì `.3` không ai trả lời (L4) → mất metadata tới khi renew. Renew (`sudo dhcpcd -n eth0`): route `via 10.100.0.254`, resolv `10.100.0.254 / 10.100.0.3`, curl rc 0.

Quan sát (**OBS-1**): lúc 19:33–19:34 file `opts` của dnsmasq **node 1** còn `option:dns-server,10.100.0.254,10.100.0.3` (IP cũ của agent 2) trong khi node 2 đã `10.100.0.254,10.100.0.253`; agent cycle trước không làm mới danh sách DNS khi agent sau đổi IP. Không kiểm lại được sau đó vì N0 đã đặt `dns_nameservers 8.8.8.8`.

### L14 — Quy tắc chọn IP (PASS; /31 SKIPPED)

Network tạm `rules-a` (gw `.254`), `rules-b` (port `p-aap` AAP `10.60.1.254`):

```
$NM dhcp-move --src-rc $SRC --network rules-a --dry-run
  ... 10.60.0.2  10.60.0.253  10.60.0.254: gateway  |  10.60.0.3  10.60.0.252  10.60.0.254: gateway
$NM dhcp-move --src-rc $SRC --network rules-b --dry-run
  ... 10.60.1.2  10.60.1.253  10.60.1.254: allowed_address_pair of port p-aap  |  .3 -> .252
$NM dhcp-move --src-rc $SRC --network rules-b --exclude 10.60.1.250-10.60.1.254 --dry-run
  ... 10.60.1.2  10.60.1.249 ...  |  10.60.1.3  10.60.1.248 ...
```

Pool `.2-.200` không chặn IP ngoài pool (Neutron nhận `.254` ở L2). `/31`: `openstack subnet create rules-31-sub --subnet-range 10.61.0.0/31 --gateway none` → Neutron 400 `Subnet has a prefix length that is incompatible with DHCP service enabled` → không có port DHCP để test → **SKIPPED** (không áp dụng).

### 1B — AAP phủ cả subnet (PASS, bằng chứng (e))

```
$O port create p-aap-all --network rules-b --allowed-address ip-address=0.0.0.0/0       -> a4bc9dc1-…
$NM dhcp-move --src-rc $SRC --network rules-b --dry-run
$NM dhcp-move --src-rc $SRC --network rules-b -y
```

Cả hai: `ERROR  rules-b  rules-b-sub  p-aap-all (a4bc9dc1-…)  port p-aap-all (a4bc9dc1-…) (-): AAP 0.0.0.0/0 covers the whole subnet 10.60.1.0/24; change the port's allowed_address_pairs to specific IPs and rerun`, `ERROR: preflight found errors; nothing changed`, **exit=3**.

### L15 — Dual-stack IPv6 (PASS)

```
$NM dhcp-move --src-rc $SRC --network dhcp-test-net6 --dry-run
  WARN  dhcp-test-net6  dhcp-test-subnet6  -  IPv6 out of scope: subnet fd50::/64 skipped, its DHCP IPs stay
$NM dhcp-move --src-rc $SRC --network dhcp-test-net6 -y      -> APPLIED: 2 ports (journal 5654e260-…)
```

Port sau: `192a1c5d… 10.51.0.253 + fd50::2`, `569d48a9… 10.51.0.254 + fd50::3` (v6 giữ nguyên); netns node 2 `tap192a1c5d-01 10.51.0.253/24 169.254.169.254/32 fd50::2/64`. **Để nguyên** (xem mục 4).

### L16 — `--verify-cmd` (PASS)

```
$NM dhcp-move --src-rc $SRC --network vlan100-net -y --verify-cmd "ssh {host} ip netns exec qdhcp-{network_id} ip -br addr show | grep -wq 10.100.0.99"
```

```
[1/2] ... P4 ACTIVE after 4.5s (gap 6.8s)
FAILED at port 1/2 ...  step: applied_api_only (API verified; --verify-cmd failed)
  reason : --verify-cmd exited 1 (API says ACTIVE, data plane not confirmed): ssh lab-ovsdhcp-1 ip netns exec qdhcp-7ac1c886-… ip -br addr show | grep -wq 10.100.0.99
ERROR: apply incomplete; ...   exit=4      journal apply_incomplete, port 1 step applied_api_only verify_cmd_rc=1
```

```
$NM dhcp-move --src-rc $SRC --network vlan100-net -y --verify-cmd "ssh {host} ip netns exec qdhcp-{network_id} ip -br addr show | grep -wq {ip}"
```

```
RESUMING journal ./journals/dhcp-move-075ea83a-… (status apply_incomplete ...)
[1/2] P4 ACTIVE after 6.9s (DHCP gap on lab-ovsdhcp-1: 9.2s API-observed)
  verify-cmd rc=0: ssh lab-ovsdhcp-1 ip netns exec qdhcp-7ac1c886-… ip -br addr show | grep -wq 10.100.0.254
[2/2] P1 .3 -> .253 ... P4 ... verify-cmd rc=0: ssh lab-ovsdhcp-2 ... grep -wq 10.100.0.253
APPLIED: 2 ports   exit=0
```

(Số "gap 9.2s" ở lần resume tính từ `removed_at` cũ, không phải gap thật — **COSM-2**.) Dọn: rollback journal `075ea83a…` → ROLLED BACK.

### L17 — M1/M5 (PASS một nửa: timing PASS, cred không admin → **BUG-DM1**)

```
$O user create nm-member --password … ; $O role add --user nm-member --project admin member
$NM dhcp-move --src-rc /root/member-openrc.sh --network vlan100-net --dry-run
```

```
Traceback ... neutron_migrate/dhcpmove/command.py:153 run -> :163 _fresh -> dhcpmove/inventory.py:48 collect -> neutron_ops.py:48 wrapper -> neutron_ops.py:232 hosting_agents
openstack.exceptions.ForbiddenException: ForbiddenException: 403: Client Error for url: http://203.0.113.211:9696/v2.0/networks/7ac1c886-…/dhcp-agents, rule:get_dhcp-agents is disallowed by policy
exit=1
```

Kỳ vọng: preflight ERROR "admin credentials required", exit 3 (README). Timing: `time $NM dhcp-move --src-rc $SRC --project admin --dry-run` (6 network, 21 port) → `real 0m2.754s`, `PLAN: 10 ports to change, 2 skipped, 3 warnings`, 5 dòng IMPACT, exit 0.

### N2 (dùng chung với net-sync) — apply cuối cùng (PASS)

`$NM dhcp-move --src-rc $SRC --network vlan100-net -y` (sau khi thêm subnet v6 `fd64::/64`): WARN v6 skip, `.2→.254` (gap 7,1 s), `.3→.253` (gap 6,9 s), journal `56e28485…`. Đây là trạng thái để lại.

## 3. Bug / quan sát

| ID | Mức | Mô tả | Repro | Nghi ngờ vị trí |
|---|---|---|---|---|
| BUG-DM1 | Medium | Credential không admin → traceback `ForbiddenException` (403 `get_dhcp-agents`) exit 1 thay vì preflight ERROR exit 3. Kiểm admin hiện chỉ bắt 403 của `GET /agents` (`command.py:36-39`); trên cloud này user `member` list agent được nhưng `GET /networks/<id>/dhcp-agents` bị policy chặn | L17 | `neutron_migrate/dhcpmove/command.py:36-39` (mở rộng bắt 403 cho `hosting_agents`/`collect` ở `:163`), `dhcpmove/inventory.py:48`, `neutron_ops.py:232` |
| BUG-DM3 | Low | rc hỏi mật khẩu + tty bị đóng (EOF ở getpass) → traceback `EOFError` exit 1 thay vì thông điệp exit 2 | L1b (`script` + stdin đóng) | `neutron_migrate/rc.py:203` (`getpass(...)` không bắt `EOFError`) |
| COSM-1 | Low | Chuỗi lỗi SDK bị lặp tiền tố: `ConflictException: ConflictException: 409: ...` (cũng với `BadRequestException`) trong dòng CONFLICT và `reason` của FAILED | L5, net-sync N13 | `neutron_migrate/common.py:46-47` `err_text` nối `type(exc).__name__` vào `str(exc)` của SDK vốn đã có tên lớp |
| COSM-2 | Low | Khi resume ở bước `applied_api_only`/`removed`, dòng `DHCP gap ... API-observed` tính từ `removed_at` của lần chạy trước tới bây giờ (9,2 s ở L16b dù agent đã ACTIVE từ lâu); nên ghi rõ "since removed_at" | L16b, L7 | `dhcpmove/engine.py:340` (`p4`: `removed = ... or parse_iso(st.get("removed_at"))`) |
| OBS-1 | Info (Neutron) | dnsmasq của agent cycle **trước** giữ `option:dns-server` với IP **cũ** của agent cycle sau (`10.100.0.254,10.100.0.3`) ít nhất ~1 phút sau khi xong; VM renew từ agent 1 nhận DNS phụ chết (khi subnet không có `dns_nameservers`). Thấy 1 lần, chưa kiểm lại. Gợi ý: IMPACT nhắc rõ, hoặc sau khi xong network thì kích agent làm mới (vd `openstack network set` no-op / remove-add lần nữa) | L2/L13 | ngoài tool (`neutron/agent/linux/dhcp.py` reload_allocations) |
| OBS-2 | Info | Dòng "manual data-plane checks" in `/var/log/kolla/neutron/dhcp-agent.log`; kolla mount thật là volume `kolla_logs` (`/var/lib/docker/volumes/kolla_logs/_data`), trên lab này file không có → chỉ là gợi ý đường dẫn | L2 | `dhcpmove/verify.py` `manual_checks` |
| OBS-3 | Info (lab) | `docker stop neutron_dhcp_agent` bị systemd kolla kéo dậy lại sau ~30 s → agent không bao giờ "chết"; phải `systemctl stop kolla-neutron_dhcp_agent-container.service` | L11 | DESIGN-V2 §14 L11 nên sửa lệnh |
| OBS-4 | Info (lab) | Neutron từ chối subnet `/31` khi `enable_dhcp` → case L14 `/31` không áp dụng cho dhcp-move | L14 | DESIGN-V2 §14 |
| OBS-5 | Info | `pkill -f dhcp-watch.sh` trong cùng dòng lệnh ssh tự giết shell của mình (bẫy đã ghi trong memory); helper dùng pattern `[d]hcp-...` và script riêng | — | `lab-tests/observers.sh` |

## 4. Trạng thái lab nguồn để lại

| Đối tượng | Trạng thái |
|---|---|
| `vlan100-net` DHCP ports | **đã dời**: `1645beea… 10.100.0.254` (node 1), `65cf5936… 10.100.0.253` (node 2, port mới tạo ở L12 thay cho `0e8c6933…` đã xóa). Subnet v4 thêm `dns_nameservers 8.8.8.8`, host_route `192.168.99.0/24 → 10.100.0.1` (N0); thêm subnet v6 `vlan100-v6 fd64::/64` SLAAC (`0ab43cd9…`) |
| `dhcp-test-net6` DHCP ports | **đã dời** `10.51.0.254` / `10.51.0.253` (L15), v6 `fd50::3/::2` giữ nguyên |
| `dhcp-test-net`, `dhcp-test-slaac`, router, VM `dhcp-vm1/2`, `l2test-src` | nguyên như trước |
| Đã xóa | `rules-a`, `rules-b`, `rules-31`, `vlan101/102/103/105/107-net`, project `proj-a`, user `nm-member`, port tạm `p-old/p-steal/p-trigger/p-aap/p-aap-all/n0-vm4-port`, VM `n0-vm4`, `/tmp/rc-prompt.sh`, `/root/member-openrc.sh`, `/root/map.yaml` |
| Config | `dhcp_agents_per_network = 2` (đã trả lại, neutron_server đã restart), 2 agent alive, cả 2 host `vlan100-net` |
| Tool | `/opt/neutron-migrate-venv` (bed1eba), `/root/nm-env.sh`, `/root/nm-lab/` (journal + log, bản sao trong repo `lab-tests/evidence-20261120/`), helper `/root/{dhcp-probe.py,dhcp-watch.sh,observers.sh,obs-node.sh,probe-loop.sh,kill-on.py,nm-notagpost.py}` (và trên node 2) |

## 5. Chạy lại 2026-11-25 (commit 2f23b40)

| Mục | Giá trị |
|---|---|
| Tool | commit **`2f23b40`** (`git archive` → `/root/nm-2f23b40.tar.gz` md5 `0f4e148a28c4191e7752a7de6c174bc5` → venv **mới** `/opt/neutron-migrate-venv-2f23b40` trên lab-ovsdhcp-1; openstacksdk 4.25.0, PyYAML 6.0.4, Python 3.12.3). Venv cũ `/opt/neutron-migrate-venv` (bed1eba) giữ nguyên |
| Env | `/root/nm-env2.sh` = `nm-env.sh` nhưng `$NM=/opt/neutron-migrate-venv-2f23b40/bin/neutron-migrate`; chạy từ `/root/nm-lab` (journal dir `./journals`, 19 journal cũ vẫn ở đó) |
| Network test | **`vlan102-net`** `b2b0923f-87d7-4e54-b4d8-2cac706feab2` tạo mới (VLAN 102, `vlan102-subnet` `0e5be251-…` `10.102.0.0/24` gw `.1` pool `.2-.200`, không VM); `vlan103-net` `a92630f2-…` tạm (R15) |
| Harness | `lab-tests/kill-on.py` (R15), `/root/pty-answer.py` (L1b: pty thật, trả lời prompt bằng ^D / dòng trống / ^C / chữ), `/root/obs-r6.sh` (bật/tắt `dhcp-watch.sh` ở 2 node, file riêng để `pkill` không giết shell gọi — bẫy OBS-5 lại dính 2 lần hôm nay). **Không** dùng `nm-notagpost.py` |
| Log | `/root/nm-lab/R6-watch-*.log` trên lab-ovsdhcp-1; bản sao log phiên ở `lab-tests/evidence-20261125/` (không commit) |

Kết quả: **L0/L1/L2 (trên vlan102-net), L1b (8 biến thể), L17 (6 biến thể), L9 regression, R15: PASS hết.** BUG-DM1, BUG-DM3, COSM-1, COSM-2 đã hết. Quan sát mới: 1 Low (OBS-DM-6, thông điệp rollback với credential member).

### L0/L1/L2 — Baseline + dry-run + apply trên vlan102-net (PASS)

```
$O network create vlan102-net --provider-network-type vlan --provider-physical-network physnet1 --provider-segment 102
$O subnet create vlan102-subnet --network vlan102-net --subnet-range 10.102.0.0/24 --allocation-pool start=10.102.0.2,end=10.102.0.200
# sau 20 s: DHCP port 730bb063-… 10.102.0.2 (lab-ovsdhcp-1), 1d64ee8b-… 10.102.0.3 (lab-ovsdhcp-2), cả 2 ACTIVE
$NM dhcp-move --src-rc $SRC --network vlan102-net --dry-run
$NM dhcp-move --src-rc $SRC --network vlan102-net -y
```

```
PLAN  730bb063-… lab-ovsdhcp-1 10.102.0.2 -> 10.102.0.254  |  1d64ee8b-… lab-ovsdhcp-2 10.102.0.3 -> 10.102.0.253 (10.102.0.254: taken by DHCP port 730bb063-… in this plan)
journal: ./journals/dhcp-move-c5884ffd-a901-427c-ab94-b1b781767291.json
[1/2] P1 10.102.0.2 -> 10.102.0.254 rev 4->5 / P2 DOWN after 2.1s / P3 / P4 ACTIVE after 4.6s (DHCP gap on lab-ovsdhcp-1: 6.8s API-observed)
[2/2] P1 10.102.0.3 -> 10.102.0.253 rev 4->5 / P2 DOWN after 2.2s / P3 / P4 ACTIVE after 4.5s (DHCP gap on lab-ovsdhcp-2: 6.8s API-observed)
APPLIED: 2 ports   exit=0
```

Đây là bước 1 cho case N4 của net-sync (LAB-TEST-NETSYNC-20261120.md §5).

### L1b — rc hỏi mật khẩu (PASS, BUG-DM3 đã hết — R14)

`/tmp/rc-prompt.sh` = `admin-openrc.sh` với dòng `read -sr OS_PASSWORD_INPUT; export OS_PASSWORD=$OS_PASSWORD_INPUT`; mọi lệnh chạy với `OS_PASSWORD` **không** export (`env -u OS_PASSWORD` / `unset OS_PASSWORD`).

| # | Lệnh | Kết quả |
|---|---|---|
| 1 | `env -u OS_PASSWORD $NM dhcp-move --src-rc /tmp/rc-prompt.sh --network vlan102-net --dry-run </dev/null` | `ERROR: rc file /tmp/rc-prompt.sh prompts for password; export OS_PASSWORD`, **exit=2** |
| 2 | `python3 /root/pty-answer.py eof -- $NM dhcp-move --src-rc /tmp/rc-prompt.sh --network vlan102-net --dry-run` (pty thật, gửi `^D` khi thấy prompt) | `OS_PASSWORD for /tmp/rc-prompt.sh:` rồi `ERROR: rc file /tmp/rc-prompt.sh prompts for password but none could be read from the terminal (EOF); export OS_PASSWORD`, **exit=2**, không traceback |
| 3 | `python3 /root/pty-answer.py empty -- $NM dhcp-move ... --dry-run` (gửi `\n`) | `ERROR: rc file /tmp/rc-prompt.sh prompts for password and an empty password was entered; export OS_PASSWORD`, **exit=2** |
| 4 | `python3 /root/pty-answer.py intr -- $NM dhcp-move ... --dry-run` (gửi `^C`) | `ERROR: password prompt for /tmp/rc-prompt.sh interrupted; export OS_PASSWORD`, **exit=2** |
| 5 | `python3 /root/pty-answer.py text:wrongpass -- $NM dhcp-move ... --dry-run` (sanity: nhánh getpass vẫn nhận chữ) | `ERROR: source cloud: authentication failed: ... (HTTP 401)`, exit=3 (đúng: mật khẩu sai) |
| 6 | `python3 /root/pty-answer.py eof -- $NM net-sync --src-rc $SRC --dst-rc /tmp/dst-prompt.sh --network vlan102-net --dry-run` | `ERROR: rc file /tmp/dst-prompt.sh prompts for password but none could be read from the terminal (EOF); export OS_PASSWORD`, **exit=2** |
| 7 | Repro 20/11: `printf "wrongpass\n" \| timeout 60 script -qec "$NM dhcp-move --src-rc /tmp/rc-prompt.sh --network vlan102-net --dry-run" /dev/null` | `OS_PASSWORD for /tmp/rc-prompt.sh: ERROR: ... none could be read from the terminal (EOF); export OS_PASSWORD`, **exit=2** (bed1eba: `EOFError` traceback exit 1) |
| 8 | `printf "\n" \| timeout 60 script -qec "..." /dev/null` | như 7, exit=2 |

Bẫy lab: `script -qec "..." /dev/null </dev/null` (stdin là `/dev/null`, không pipe) thì util-linux 2.39.3 **không** chuyển EOF vào pty → tool treo ở prompt mãi (phải `pkill`); đó là hành vi của `script`, không phải tool, nên dùng `pty-answer.py` để tạo EOF thật.

### L17 — credential không admin (PASS, BUG-DM1 đã hết — R13)

```
$O user create nm-member --password … ; $O role add --user nm-member --project admin member      # /root/member-openrc.sh
$NM dhcp-move --src-rc /root/member-openrc.sh --network vlan102-net --dry-run
$NM dhcp-move --src-rc /root/member-openrc.sh --network vlan102-net -y
```

Cả hai: `dhcp-move  cloud=http://203.0.113.211:5000  user=nm-member  project=admin  mode=dry-run|apply` rồi

```
ERROR: admin credentials required on the source cloud: ForbiddenException: 403: Client Error for url: http://203.0.113.211:9696/v2.0/networks/b2b0923f-…/dhcp-agents, rule:get_dhcp-agents is disallowed by policy
exit=3
```

Không traceback; tiền tố lớp chỉ một lần (COSM-1 hết).

Biến thể rollback: `$NM dhcp-move --src-rc /root/member-openrc.sh --rollback journals/dhcp-move-c5884ffd-….json --dry-run` → ROLLBACK PLAN in đủ 2 port, rồi `ERROR vlan102-net - 1d64ee8b-… DHCP agent not found` ×2, `ERROR: rollback preflight found errors; nothing changed`, exit=3. Đúng mã thoát nhưng thông điệp sai bản chất: với member, `GET /v2.0/agents` trên cloud này trả **danh sách rỗng** (policy lọc, không 403 — `openstack network agent list --agent-type dhcp` với member in rỗng) nên tool kết luận "agent not found" (**OBS-DM-6**, Low). Dọn: `$O user delete nm-member`, xóa `/root/member-openrc.sh`.

### L9 regression — rollback + apply với data plane (PASS)

```
ssh <node> bash /root/obs-r6.sh start $N2          # dhcp-watch.sh ở 2 node, N2=b2b0923f-…
$NM dhcp-move --src-rc $SRC --rollback journals/dhcp-move-c5884ffd-a901-427c-ab94-b1b781767291.json -y
$NM dhcp-move --src-rc $SRC --network vlan102-net -y
```

```
ROLLBACK [1/2] lab-ovsdhcp-2 P1 10.102.0.253 -> 10.102.0.3 rev 9->10 / P2 DOWN after 2.2s / P3 / P4 ACTIVE after 4.5s (gap 6.8s)
         [2/2] lab-ovsdhcp-1 P1 10.102.0.254 -> 10.102.0.2 rev 9->10 / P2 DOWN after 2.2s / P3 / P4 ACTIVE after 4.5s (gap 6.8s)
ROLLED BACK: 2 ports   exit=0      journal c5884ffd status rolled_back, rollback.step restored ×2, gap 6.8/6.8
APPLY    journal ./journals/dhcp-move-316cd2bd-ada7-45e4-9712-2aa8fe47367e.json
         [1/2] lab-ovsdhcp-1 P1 10.102.0.2 -> 10.102.0.254 rev 14->15 ... P4 ACTIVE after 4.5s (gap 6.9s)
         [2/2] lab-ovsdhcp-2 P1 10.102.0.3 -> 10.102.0.253 rev 14->15 ... P4 ACTIVE after 4.6s (gap 6.9s)
APPLIED: 2 ports   exit=0          journal 316cd2bd status applied, gap 6.9/6.9
```

Data plane (`obs-r6.sh show`: `ip netns exec qdhcp-$N2 ip -br -4 a`, `docker ps | grep dnsmasq_qdhcp-$N2`, `ss -lunp` trong netns):

| Thời điểm | lab-ovsdhcp-1 | lab-ovsdhcp-2 |
|---|---|---|
| sau rollback | `tap730bb063-1c 169.254.169.254/32 10.102.0.2/24`; container `neutron_dhcp_agent_dnsmasq_qdhcp-b2b0923f-…`; dnsmasq nghe `10.102.0.2:53`, `0.0.0.0:67` | `tap1d64ee8b-ba 169.254.169.254/32 10.102.0.3/24`; container có; nghe `10.102.0.3:53`, `0.0.0.0:67` |
| sau apply | `... 10.102.0.254/24`; container có; nghe `10.102.0.254:53` | `... 10.102.0.253/24`; container có; nghe `10.102.0.253:53` |

Watch (0,5 s): rollback node 2 `05:46:57.89` mất netns → `05:47:03.86` nghe `10.102.0.3:53` = **6,0 s**; rollback node 1 `05:47:10.68` → `05:47:17.74` = **7,1 s**; apply node 1 `05:47:24.06` → `05:47:30.13` = **6,1 s**; apply node 2 `05:47:36.77` → `05:47:43.32` = **6,6 s**. Khớp số đo 20/11 (6,3–6,8 s). Port list API sau mỗi bước đúng `.3/.2` rồi `.253/.254`, ACTIVE.

### R15 (COSM-2) — resume sau crash P2 không in gap giả (PASS)

```
python3 /root/kill-on.py "P2 removed" -- $NM dhcp-move --src-rc $SRC --network vlan103-net -y
  P1 fixed_ips 10.103.0.2 -> 10.103.0.254  rev 4->5
  P2 removed from agent lab-ovsdhcp-1; port reserved_dhcp_port, DOWN after 2.2s
  KILLED SIGKILL at 05:48:37.473        journal ede0ac92-… in_progress, port 6b120883 step=removed removed_at 22:48:35.302Z
$NM dhcp-move --src-rc $SRC --network vlan103-net -y
  RESUMING journal ./journals/dhcp-move-ede0ac92-… (status in_progress ...)
  [1/2] P3 added to agent lab-ovsdhcp-1
        P4 ACTIVE after 2.3s (DHCP gap on lab-ovsdhcp-1 not measured: agent removed in an earlier run at 2026-11-24T22:48:35.302Z)
  [2/2] P1 .3 -> .253 ... P4 ACTIVE after 4.5s (DHCP gap on lab-ovsdhcp-2: 6.8s API-observed)
  APPLIED: 2 ports   exit=0            journal: port 1 gap_seconds = null, port 2 = 6.8
```

(Khác L7 20/11: không cần port mồi, tool tự P3 ở lần chạy lại.) Dọn: `--rollback journals/dhcp-move-ede0ac92-….json -y` → ROLLED BACK; `$O network delete vlan103-net vlan105-net`.

### Quan sát mới

| ID | Mức | Mô tả | Repro | Nghi ngờ vị trí |
|---|---|---|---|---|
| OBS-DM-6 | Low | `--rollback` với credential member: `GET /agents` trả rỗng (policy lọc, không 403) nên preflight báo `DHCP agent not found` ×N thay vì `admin credentials required`; exit 3 đúng nhưng người vận hành dễ đi tìm agent "mất" | L17 rollback | `dhcpmove/command.py` `run_rollback` (nên coi "0 agent DHCP alive" như thiếu quyền, hoặc kiểm `GET /networks/<id>/dhcp-agents` để lấy 403 như nhánh apply) |
| OBS-5 (nhắc lại) | Info (lab) | `pkill -f "[r]c-prompt.sh"` vẫn giết chính shell `bash -c` đang chạy vì dòng lệnh đó có `rm -f /tmp/rc-prompt.sh`; `pkill -f "[d]hcp-watch.sh"` cũng giết shell có `nohup bash /root/dhcp-watch.sh`. Luôn để pkill trong file script riêng (`obs-r6.sh`) | — | lab |

### Trạng thái lab nguồn để lại (25/11)

| Đối tượng | Trạng thái |
|---|---|
| `vlan102-net` `b2b0923f-…` | **giữ**: VLAN 102, `10.102.0.0/24`, DHCP `730bb063… 10.102.0.254` (node 1), `1d64ee8b… 10.102.0.253` (node 2), ACTIVE, journal apply `316cd2bd-…`; đã net-sync sang đích (xem LAB-TEST-NETSYNC §5) |
| `vlan100-net`, `dhcp-test-net6`, `dhcp-test-net`, `dhcp-test-slaac`, router, VM `l2test-src`/`dhcp-vm1/2` | nguyên như §4 (vlan100 DHCP `.254/.253`) |
| Đã xóa | `vlan103-net`, `vlan105-net`, user `nm-member`, `/root/member-openrc.sh`, `/root/member-dst-openrc.sh`, `/tmp/rc-prompt.sh`, `/tmp/dst-prompt.sh`, port tạm trên đích `p-fixed20` |
| Config | `dhcp_agents_per_network = 2` không đổi, 2 agent alive |
| Tool | `/opt/neutron-migrate-venv-2f23b40` (mới) + `/opt/neutron-migrate-venv` (bed1eba); `/root/nm-env2.sh`; `/root/nm-lab/journals/` 27 file (+8 hôm nay), `/root/nm-lab/journals2/` 1 file (test R10); helper `/root/{kill-before-settags.py,pty-answer.py,obs-r6.sh,r6.sh,r7.sh}`; nguồn `/root/neutron-migrate-2f23b40/`, `/root/nm-2f23b40.tar.gz` |
