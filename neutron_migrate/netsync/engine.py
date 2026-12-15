"""net-sync per-network state machine on the dest cloud (DESIGN-NETSYNC §8).

N1 network_creating (written BEFORE create_network) -> network_created
N2 per subnet: subnet_creating (BEFORE create_subnet) -> created; X recomputed first
N3 verify (pool == [X,X], DHCP flag, metadata port == X, mtu) -> done
"""

from __future__ import annotations

from typing import NoReturn

from openstack import exceptions

from neutron_migrate import display
from neutron_migrate import journal as jmod
from neutron_migrate.common import err_text
from neutron_migrate.display import out
from neutron_migrate.netsync import match as match_mod
from neutron_migrate.netsync.attrs import create_subnet_body
from neutron_migrate.netsync import metadata_ip
from neutron_migrate.netsync.metadata_ip import DISTRIBUTED_OWNER
from neutron_migrate.netsync.planner import pools_text, single_pool


class NetFailed(Exception):
    def __init__(self, reason: str, subnet: str = "-", nothing_created: bool = False):
        super().__init__(reason)
        self.subnet = subnet
        self.nothing_created = nothing_created


class SyncEngine:
    def __init__(self, src_ops, dst_ops, rt, journal, *, dst_physnet: str, skip_first: int, exclude,
                 continue_cmd: str, rollback_cmd: str):
        self.src = src_ops
        self.dst = dst_ops
        self.rt = rt
        self.journal = journal
        self.dst_physnet = dst_physnet
        self.skip_first = skip_first
        self.exclude = exclude
        self.continue_cmd = continue_cmd
        self.rollback_cmd = rollback_cmd
        self.exts = dst_ops.extension_aliases()
        self.aborted = False  # dest refused the very first create: nothing exists, journal 'aborted'

    def set_step(self, n: dict, step: str, detail: str = "") -> None:
        n["apply"]["step"] = step
        n["apply"]["error"] = None
        n.setdefault("history", []).append({"at": self.journal.now(), "phase": "apply", "step": step,
                                            "detail": detail})

    def fail(self, reason: str, subnet: str = "-") -> NoReturn:
        raise NetFailed(reason, subnet)

    # ------------------------------------------------------------------ loop
    def run(self, entries: list[dict]) -> bool:
        total = len(entries)
        for idx, n in enumerate(entries, 1):
            s = n["src"]
            head = (f"[{idx}/{total}] net={display.label(s['name'], s['id'])} "
                    f"vlan={s['vlan'] if s['type'] == 'vlan' else 'flat'} mtu={s['mtu']}")
            st = n["apply"]["step"]
            if st == "skipped":
                out(f"{head}  SKIP (match: {n['dst']['id']})")
                continue
            if st == "done":
                out(f"{head}  already done ({n['dst']['id']})")
                continue
            out(head)
            try:
                self.process(n)
            except NetFailed as exc:
                if exc.nothing_created and not self.created_anything():
                    self.abort(n, str(exc))
                    return False
                self.failed(n, idx, total, str(exc), exc.subnet)
                return False
            except KeyboardInterrupt:
                self.failed(n, idx, total, "interrupted (Ctrl-C)", "-")
                return False
            except exceptions.SDKException as exc:
                self.failed(n, idx, total, err_text(exc), "-")
                return False
        return True

    def process(self, n: dict) -> None:
        st = n["apply"]["step"]
        if st in ("pending", "network_creating"):
            self.n1(n, resumed=(st == "network_creating"))
        else:
            if not n["dst"]["id"] or self.dst.get_network(n["dst"]["id"]) is None:
                self.fail(f"dest resource deleted outside tool: network {n['dst']['id']}")
        if n["apply"]["step"] == "network_created":
            self.n2(n)
            self.set_step(n, "subnets_created")
            self.journal.save()
        self.n3(n)

    # ------------------------------------------------------------------ N1
    def _adopt_candidate(self, n: dict):
        src = n["src"]
        q = {"provider_network_type": src["type"], "provider_physical_network": self.dst_physnet}
        if src["type"] == "vlan":
            q["provider_segmentation_id"] = src["vlan"]
        cands = self.dst.networks(**q)
        if not cands:
            return None, None
        d = cands[0]
        if match_mod.marker(src["id"]) in (d.tags or []):
            return d, "tag"
        created = jmod.parse_iso(d.created_at)
        j_created = jmod.parse_iso(self.journal.data.get("created_at"))
        if (d.name == src["name"] and not self.dst.subnets_of(d.id) and created is not None
                and j_created is not None and created >= j_created - match_mod.ADOPT_SKEW_SECONDS):
            return d, "name"
        self.fail(f"vlan {src['vlan']} exists on dest as {display.name_and_id(d.name, d.id)} which this journal "
                  f"did not create (no tag {match_mod.marker(src['id'])}; name, empty subnets and created_at within "
                  f"{match_mod.ADOPT_SKEW_SECONDS} s do not all match); {match_mod.adopt_hint(src['id'], d.id)}")

    def n1(self, n: dict, resumed: bool) -> None:
        d = None
        if resumed:
            d, how = self._adopt_candidate(n)
            if d is not None:
                if how == "name":
                    out(f"  WARN adopting untagged dest network {d.id} (same name, no subnets, created after the "
                        "journal)")
                    self.dst.set_tags("network", d.id, n["network_tags"])
                else:
                    out(f"  adopting dest network {d.id} (tag {match_mod.marker(n['src']['id'])})")
        if d is None:
            self.set_step(n, "network_creating")
            self.journal.save()
            try:
                d = self.dst.create_network(dict(n["network_attrs"]))
            except exceptions.BadRequestException as exc:
                # 400 from POST /networks: nothing was created for this network
                if "mtu" in str(exc).lower():
                    raise NetFailed(f"dest rejected mtu {n['src']['mtu']} for {self.dst_physnet}: {err_text(exc)}; "
                                    "raise physical_network_mtus on dest", nothing_created=True) from None
                raise NetFailed(f"dest rejected the network create: {err_text(exc)}", nothing_created=True) from None
            # tags are always PUT after the create (lab BUG-NS1); a crash in between is covered by the
            # resume adopt-by-name path (same name, no subnets, created_at within the skew tolerance)
            self.dst.set_tags("network", d.id, n["network_tags"])
        n["dst"]["id"] = d.id
        meta = self.dst.ports_of(d.id, device_owner=DISTRIBUTED_OWNER)
        n["dst"]["metadata_port_id"] = meta[0].id if meta else None
        self.set_step(n, "network_created", d.id)
        self.journal.save()
        out(f"  N1 network {d.id}")

    # ------------------------------------------------------------------ N2
    def _x_now(self, n: dict, se: dict) -> str | None:
        src_net = n["src"]["id"]
        v4 = [s for s in self.src.subnets_of(src_net) if s.ip_version == se.get("ip_version", 4)]
        if not any(s.id == se["src_id"] for s in v4):
            self.fail(f"source subnet {se['src_id']} no longer exists", se["cidr"])
        issues: list = []
        choices = metadata_ip.choose_all(self.src.ports_of(src_net), v4, self.dst.ports_of(n["dst"]["id"]),
                                         self.exclude, self.skip_first, n["src"]["name"], issues)
        errs = [i.reason for i in issues if i.is_error]
        if errs:
            self.fail("; ".join(errs), se["cidr"])
        return choices[se["src_id"]].ip

    def finish_ipv6_pool(self, se: dict, subnet) -> None:
        """Neutron treats [] on POST as default pools. Bootstrap with a safe IP,
        trigger metadata allocation via PUT, then clear the pool via a second PUT.
        A crash at either PUT is resumable from the recorded singleton pool.
        """
        if not subnet.allocation_pools:
            return
        seed_pool = single_pool(se.get("seed_ip"))
        if not seed_pool or list(subnet.allocation_pools) != seed_pool:
            self.fail("IPv6 subnet pool differs from the journal's bootstrap pool", se["cidr"])
        self.dst.update_subnet_pools(subnet.id, seed_pool)
        result = self.dst.update_subnet_pools(subnet.id, [])
        if result.allocation_pools:
            self.fail("dest refused to clear IPv6 allocation pool", se["cidr"])
        out(f"  N2 IPv6 pool cleared after safe bootstrap {se['seed_ip']}")

    def n2(self, n: dict) -> None:
        dst_id = n["dst"]["id"]
        for se in n["subnets"]:
            if se["step"] == "created":
                if self.dst.get_subnet(se["dst_id"]) is None:
                    self.fail(f"dest resource deleted outside tool: subnet {se['dst_id']}", se["cidr"])
                continue
            existing = [s for s in self.dst.subnets_of(dst_id)
                        if match_mod.norm_cidr(s.cidr) == se["cidr"]]
            if existing:
                s = existing[0]
                if se.get("ip_version", 4) == 6:
                    self.finish_ipv6_pool(se, s)
                    s = self.dst.get_subnet(s.id)
                if list(s.allocation_pools or []) != single_pool(se["metadata_ip"]):
                    self.fail(f"dest subnet {s.id} ({se['cidr']}) has pool [{pools_text(s.allocation_pools)}], "
                              f"expected [{se['metadata_ip']}]", se["cidr"])
                if se["tags"] and se["tags"][-1] not in (s.tags or []):  # crash between create and set_tags
                    self.dst.set_tags("subnet", s.id, se["tags"])
                se["dst_id"] = s.id
                se["step"] = "created"
                self.journal.save()
                out(f"  N2 subnet {se['cidr']} {s.id} adopted (pool [{se['metadata_ip'] or ''}])")
                continue
            ipv6 = se.get("ip_version", 4) == 6
            if ipv6:
                source = next((s for s in self.src.subnets_of(n["src"]["id"]) if s.id == se["src_id"]), None)
                if source is None or any(getattr(source, k) != se["attrs"].get(k)
                                         for k in ("cidr", "ipv6_ra_mode", "ipv6_address_mode")):
                    self.fail("source IPv6 subnet or modes changed since plan", se["cidr"])
            x = self._x_now(n, se)
            if x is None:
                self.fail(f"no assignable address for metadata port in {se['cidr']}", se["cidr"])
            if ipv6:
                se["seed_ip"] = x
            elif x != se["metadata_ip"]:
                out(f"  WARN metadata IP for {se['cidr']} changed since plan: {se['metadata_ip']} -> {x}")
                se["metadata_ip"] = x
            attrs = create_subnet_body(se["attrs"])
            attrs["network_id"] = dst_id
            attrs["allocation_pools"] = single_pool(x)
            se["step"] = "subnet_creating"
            self.journal.save()
            try:
                s = self.dst.create_subnet(attrs)
            except exceptions.ConflictException as exc:
                self.fail(f"create_subnet {se['cidr']}: {err_text(exc)} (not replanned)", se["cidr"])
            self.dst.set_tags("subnet", s.id, se["tags"])
            se["dst_id"] = s.id
            if ipv6:
                self.journal.save()
                self.finish_ipv6_pool(se, s)
            se["step"] = "created"
            self.journal.save()
            meta = ""
            if se["enable_dhcp"] and not ipv6:
                ips = [f["ip_address"] for p in self.dst.ports_of(dst_id, device_owner=DISTRIBUTED_OWNER)
                       for f in p.fixed_ips if f["subnet_id"] == s.id]
                meta = f" metadata {ips[0] if ips else '-'}{' OK' if ips == [x] else ''}"
            out(f"  N2 subnet {se['cidr']} {s.id} pool [{'' if ipv6 else x}]{meta}")

    # ------------------------------------------------------------------ N3
    def n3(self, n: dict) -> None:
        dst_id = n["dst"]["id"]
        net = self.dst.get_network(dst_id)
        if net is None:
            self.fail(f"dest resource deleted outside tool: network {dst_id}")
        if n["src"]["mtu"] and net.mtu != n["src"]["mtu"]:
            self.fail(f"dest mtu {net.mtu} != source mtu {n['src']['mtu']}")
        metas = self.dst.ports_of(dst_id, device_owner=DISTRIBUTED_OWNER)
        if len(metas) > 1:
            self.fail(f"{len(metas)} network:distributed ports on dest network: {', '.join(p.id for p in metas)}")
        if not metas:
            out("  WARN no network:distributed port on dest (ovn_metadata disabled / not OVN?): verified pool only")
        for se in n["subnets"]:
            s = self.dst.get_subnet(se["dst_id"]) if se["dst_id"] else None
            if s is None:
                self.fail(f"dest resource deleted outside tool: subnet {se['dst_id']}", se["cidr"])
            if s.ip_version != se.get("ip_version", 4):
                self.fail("dest IP version differs from source", se["cidr"])
            if list(s.allocation_pools or []) != single_pool(se["metadata_ip"]):
                self.fail(f"dest pool [{pools_text(s.allocation_pools)}] != [{se['metadata_ip']}]", se["cidr"])
            if bool(s.enable_dhcp) != bool(se["enable_dhcp"]):
                self.fail(f"dest enable_dhcp={s.enable_dhcp} != source {se['enable_dhcp']}", se["cidr"])
            if se.get("ip_version", 4) == 6:
                for key in ("ipv6_ra_mode", "ipv6_address_mode"):
                    if getattr(s, key) != se["attrs"].get(key):
                        self.fail(f"dest {key} differs from source", se["cidr"])
            se["dst_pools"] = list(s.allocation_pools or [])
            if metas and se["enable_dhcp"] and se.get("ip_version", 4) == 4:
                ips = [f["ip_address"] for f in metas[0].fixed_ips if f["subnet_id"] == s.id]
                if ips != [se["metadata_ip"]]:
                    self.fail(f"metadata port {metas[0].id} has {display.ips_text(ips)} on {se['cidr']}, expected "
                              f"{se['metadata_ip']}", se["cidr"])
                se["metadata_ip_actual"] = ips[0]
                n["dst"]["metadata_port_id"] = metas[0].id
        self.set_step(n, "done")
        self.journal.save()
        out("  N3 done")

    def created_anything(self) -> bool:
        for x in self.journal.data["networks"]:
            if x["action"] == "skip":
                continue
            if x["dst"].get("id") or x["apply"]["step"] in ("network_created", "subnets_created", "done"):
                return True
            if any(se.get("dst_id") and se.get("step") != "existing" for se in x["subnets"]):
                return True
        return False

    def abort(self, n: dict, reason: str) -> None:
        """Dest rejected the first create: nothing exists on dest, so this is an ERROR (exit 3), and the
        journal is marked 'aborted' so it neither blocks nor gets resumed by the next run (lab OBS-NS3)."""
        n["apply"]["error"] = display.redact(reason)
        self.journal.status = "aborted"
        self.journal.save()
        self.aborted = True
        out()
        out(f"ERROR at network {display.name_and_id(n['src']['name'], n['src']['id'])}: {display.redact(reason)}")
        out(f"  nothing was created on dest; journal {self.journal.path} marked 'aborted' (no rollback needed)")
        out("  fix the cause and rerun the same command")

    # ------------------------------------------------------------------ FAILED
    def failed(self, n: dict, idx: int, total: int, reason: str, subnet: str) -> None:
        n["apply"]["error"] = display.redact(reason)
        self.journal.status = "apply_incomplete"
        self.journal.save()
        created = []
        for x in self.journal.data["networks"]:
            if x["apply"]["step"] in ("network_created", "subnets_created", "done") or (
                    x is n and x["dst"]["id"] and x["apply"]["step"] != "skipped"):
                if x["dst"]["id"] and x["action"] != "skip":
                    created.append(f"network {x['dst']['id']} ({x['src']['name']})")
                for se in x["subnets"]:
                    if se["step"] == "created" and se["dst_id"]:
                        created.append(f"subnet {se['dst_id']} ({se['cidr']})")
        pending = [x for x in self.journal.data["networks"] if x["apply"]["step"] == "pending" and x is not n]
        s = n["src"]
        title = (f"FAILED at network {idx}/{total}  network={display.name_and_id(s['name'], s['id'])}  "
                 f"subnet={subnet}")
        created_txt = f"{len(created)} resource{'s' if len(created) != 1 else ''}"
        for c in created:
            created_txt += f"\n{c}"
        display.print_failed(title, [
            ("step", n["apply"]["step"]),
            ("reason", reason),
            ("created", created_txt),
            ("not created", f"{len(pending)} network{'s' if len(pending) != 1 else ''}  (pending)"),
            ("journal", self.journal.path),
            ("continue", f"{self.continue_cmd}     (same command; resumes automatically)"),
            ("rollback", self.rollback_cmd),
        ])


def manual_checks(entries: list[dict]) -> list[str]:
    lines = []
    for n in entries:
        if n["apply"]["step"] != "done":
            continue
        for se in n["subnets"]:
            if not se.get("dst_id"):
                continue
            if se.get("ip_version", 4) == 6:
                lines.append(f"check IPv6 RA, DHCPv6 (unless SLAAC), DNS and connectivity from a dest VM on "
                             f"subnet {se['dst_id']}; no IPv4 metadata route is expected for {se['cidr']}")
                continue
            lines.append(f"docker exec ovn_northd ovn-nbctl --no-leader-only find DHCP_Options "
                         f"external_ids:subnet_id={se['dst_id']}   # expect classless_static_route with "
                         f"169.254.169.254/32,{se['metadata_ip']} and server_id={se['gateway_ip'] or '<metadata ip>'}")
        lines.append(f"on a dest compute with a VM of the network: ip netns exec ovnmeta-{n['dst']['id']} ip -br addr")
    return lines

