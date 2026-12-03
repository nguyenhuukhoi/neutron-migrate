"""Per-port state machine for apply and rollback (DESIGN-V2 §3, §4, §8).

Order A: P1 update fixed_ips (If-Match) -> P2 remove agent from network -> P3 add it
back -> P4 verify. One port at a time; ``--pause`` between ports. Rollback runs the
same machine with before/after swapped and ``rb_*`` step names.

Journal discipline:
* ``ip_updated`` is written BEFORE the PUT; nothing (no journal write, no extra API
  call) happens between the PUT and the remove call;
* ``removed`` / ``added`` / ``applied`` are written AFTER the call succeeded, so a crash
  can never make a rerun believe an agent was cycled when it was not.
"""

from __future__ import annotations

from typing import NoReturn

from openstack import exceptions

from neutron_migrate import display, ipplan
from neutron_migrate import journal as jmod
from neutron_migrate.common import err_text, same_fixed
from neutron_migrate.display import out
from neutron_migrate.dhcpmove import planner, verify
from neutron_migrate.dhcpmove.inventory import DHCP_OWNER, agent_for_device, collect
from neutron_migrate.neutron_ops import RESERVED_DHCP_PORT

RB_NAMES = {
    "ip_updated": "rb_ip_updated",
    "removed": "rb_removed",
    "added": "rb_added",
    "applied_api_only": "rb_applied_api_only",
    "applied": "restored",
}
RB_REVERSE = {v: k for k, v in RB_NAMES.items()}


class PortFailed(Exception):
    pass


class SkipEntry(Exception):
    pass


def v4_change(src: list, dst: list) -> str:
    a = verify.all_ips(src)
    b = verify.all_ips(dst)
    return f"{display.ips_text(a)} -> {display.ips_text(b)}"


class Engine:
    def __init__(self, ops, rt, journal, *, phase: str, agents: list, opts, continue_cmd: str,
                 rollback_cmd: str):
        assert phase in ("apply", "rollback")
        self.ops = ops
        self.rt = rt
        self.journal = journal
        self.phase = phase
        self.key = phase
        self.agents = agents
        self.opts = opts
        self.continue_cmd = continue_cmd
        self.rollback_cmd = rollback_cmd
        self._removed_ts: dict[str, float] = {}
        self._added_ts: dict[str, float] = {}

    # ------------------------------------------------------------------ step helpers
    def src(self, e: dict) -> list:
        return e["before"] if self.phase == "apply" else e["after"]

    def dst(self, e: dict) -> list:
        return e["after"] if self.phase == "apply" else e["before"]

    def step(self, e: dict) -> str | None:
        raw = (e.get(self.key) or {}).get("step")
        if raw in (None, "pending"):
            return None
        return RB_REVERSE.get(raw, raw) if self.phase == "rollback" else raw

    def set_step(self, e: dict, step: str, detail: str = "") -> None:
        name = RB_NAMES.get(step, step) if self.phase == "rollback" else step
        st = e.setdefault(self.key, {})
        st["step"] = name
        st["error"] = None
        e.setdefault("history", []).append(
            {"at": self.journal.now(), "phase": self.phase, "step": name, "detail": detail})

    def save(self) -> None:
        self.journal.save()

    def fail(self, reason: str) -> NoReturn:
        raise PortFailed(reason)

    def other_agent(self, device_id: str, network_id: str):
        return agent_for_device(self.agents, device_id, network_id)

    def adopted_reason(self, e: dict, device_id: str) -> str:
        other = self.other_agent(device_id, e["network_id"])
        who = f"{other.host} ({other.id})" if other else device_id
        return (f"port adopted by agent {who}, not {e['agent']['host']}; manual fix: "
                f"openstack network agent remove network --dhcp {other.id if other else '<agent>'} "
                f"{e['network_id']}; then openstack network agent add network --dhcp {e['agent']['id']} "
                f"{e['network_id']}")

    # ------------------------------------------------------------------ main loop
    def run(self, entries: list[dict]) -> bool:
        self.entries = entries
        total = len(entries)
        acted = False
        for idx, e in enumerate(entries, 1):
            head = (f"[{idx}/{total}] net={display.label(e.get('network_name'), e['network_id'])} "
                    f"({e['network_id']}) port={e['port_id']} agent={e['agent']['host']}")
            if self.phase == "apply" and e["apply"]["step"] == "skipped":
                out(f"{head}  SKIP (already at target)")
                continue
            if self.step(e) == "applied":
                out(f"{head}  already {'applied' if self.phase == 'apply' else 'restored'}")
                continue
            if acted and self.opts.pause > 0:
                out(f"  pause {self.opts.pause:g}s")
                try:
                    self.rt.sleep(self.opts.pause)
                except KeyboardInterrupt:
                    self.failed(e, idx, total, "interrupted (Ctrl-C) during --pause, before this port started")
                    return False
            acted = True
            out(head)
            try:
                self.process(e)
            except SkipEntry:
                continue
            except PortFailed as exc:
                self.failed(e, idx, total, str(exc))
                return False
            except KeyboardInterrupt:
                self.failed(e, idx, total, "interrupted (Ctrl-C)")
                return False
            except exceptions.SDKException as exc:
                self.failed(e, idx, total, err_text(exc))
                return False
        return True

    def process(self, e: dict) -> None:
        port = self.ops.get_port(e["port_id"])
        if self.unsent_put(e, port):
            self.set_step(e, "applied", "apply PUT never reached Neutron: nothing to restore, no agent cycle")
            self.save()
            out(f"  RESTORED without agent cycle: fixed_ips already "
                f"{display.ips_text(verify.all_ips(self.dst(e)))} (the apply PUT never reached Neutron)")
            return
        action = self.decide(e, port)
        if action == "P1":
            port = self.p1(e, port)
            action = "P2" if port.device_id == e["agent"]["device_id"] else "P3"
        if action == "P2":
            action = self.p2(e)
        if action == "P3":
            self.p3(e)
        self.p4(e)

    def unsent_put(self, e: dict, port) -> bool:
        """Rollback of an entry stuck at apply step ip_updated whose PUT never reached Neutron:
        live fixed_ips == original, device_id ours, no revision_after (review F9)."""
        return (self.phase == "rollback" and self.step(e) is None and e["apply"]["step"] == "ip_updated"
                and e.get("revision_after") is None and port is not None
                and port.device_id == e["agent"]["device_id"] and same_fixed(port.fixed_ips, e["before"]))

    def decide(self, e: dict, port) -> str:
        """Reconcile journal step with the live port (DESIGN-V2 §3.4)."""
        if port is None:
            self.fail("port no longer exists")
        if port.network_id != e["network_id"]:
            self.fail(f"port moved to network {port.network_id}")
        if port.device_owner != DHCP_OWNER:
            self.fail(f"device_owner changed to {port.device_owner}")
        dev = port.device_id
        ours = e["agent"]["device_id"]
        if dev not in (ours, RESERVED_DHCP_PORT):
            if self.other_agent(dev, e["network_id"]):
                self.fail(self.adopted_reason(e, dev))
            self.fail(f"unexpected device_id {dev}")
        src, dst = self.src(e), self.dst(e)
        if same_fixed(port.fixed_ips, src) and not same_fixed(src, dst):
            return "P1"
        if same_fixed(port.fixed_ips, dst):
            if dev == RESERVED_DHCP_PORT:
                return "P3"
            if self.step(e) in (None, "ip_updated"):
                return "P2"
            return "P4"
        self.fail("fixed_ips changed outside the tool: now "
                  f"{display.ips_text(f['ip_address'] for f in port.fixed_ips)}; expected "
                  f"{display.ips_text(f['ip_address'] for f in src)} or "
                  f"{display.ips_text(f['ip_address'] for f in dst)}")

    # ------------------------------------------------------------------ P1
    def p1(self, e: dict, port):
        replanned = False
        while True:
            if port is None or not same_fixed(port.fixed_ips, self.src(e)):
                self.fail("port fixed_ips changed before update")
            if port.device_id not in (e["agent"]["device_id"], RESERVED_DHCP_PORT):
                self.fail(self.adopted_reason(e, port.device_id))
            rev = port.revision_number
            if self.phase == "apply":
                e["revision_before"] = rev
            self.set_step(e, "ip_updated", f"rev {rev}: {v4_change(self.src(e), self.dst(e))}")
            self.save()
            try:
                newp = self.ops.update_fixed_ips(e["port_id"], self.dst(e), rev)
            except (exceptions.ConflictException, exceptions.PreconditionFailedException) as exc:
                if self.phase == "rollback":
                    self.fail(f"{err_text(exc)} (rollback target is fixed; free that IP and rerun)")
                if replanned:
                    self.fail(f"{err_text(exc)} (replan also failed)")
                out(f"  CONFLICT {err_text(exc)}: replanning once")
                old = v4_change(self.src(e), self.dst(e))
                self.replan(e)
                replanned = True
                out(f"  REPLAN {old}  =>  {v4_change(self.src(e), self.dst(e))}")
                if same_fixed(self.src(e), self.dst(e)):
                    e["apply"]["step"] = "skipped"
                    self.save()
                    out("  SKIP (already at target after replan)")
                    raise SkipEntry() from None
                self.save()
                port = self.ops.get_port(e["port_id"])
                continue
            break
        if not same_fixed(newp.fixed_ips, self.dst(e)):
            self.fail("update returned fixed_ips "
                      f"{display.ips_text(f['ip_address'] for f in newp.fixed_ips)}")
        if self.phase == "apply":
            e["revision_after"] = newp.revision_number
        out(f"  P1 fixed_ips {v4_change(self.src(e), self.dst(e))}  rev {rev}->{newp.revision_number}")
        return newp

    def replan(self, e: dict) -> None:
        net = self.ops.get_network(e["network_id"])
        if net is None:
            self.fail("network no longer exists")
        inv = collect(self.ops, net)
        issues: list = []
        planner.replan_entries(inv, self.journal.data["ports"], [e],
                               ipplan.parse_exclude(self.journal.data["selection"].get("exclude")), issues,
                               include_ipv6=bool(self.journal.data["selection"].get("include_ipv6")))
        errs = [i for i in issues if i.is_error]
        if errs:
            self.fail("replan: " + "; ".join(i.reason for i in errs))

    # ------------------------------------------------------------------ P2
    def p2(self, e: dict) -> str:
        agent = e["agent"]
        net = e["network_id"]
        try:
            self.ops.remove_agent(agent["id"], net)
            note = ""
        except exceptions.NotFoundException as exc:
            note = f" (remove returned {err_text(exc)})"
        t = self.rt.time()
        self._removed_ts[e["port_id"]] = t
        st = e.setdefault(self.key, {})
        st["removed_at"] = jmod.iso(t)
        self.set_step(e, "removed", f"agent {agent['host']}{note}")
        self.save()
        port = self.ops.get_port(e["port_id"])
        if port is None:
            self.fail("port disappeared after remove")
        if port.device_id == RESERVED_DHCP_PORT:
            deadline = t + self.opts.down_timeout
            while port.status != "DOWN" and self.rt.time() < deadline:
                self.rt.sleep(verify.POLL_INTERVAL)
                port = self.ops.get_port(e["port_id"]) or port
                if port.device_id != RESERVED_DHCP_PORT:
                    break
            if port.device_id == RESERVED_DHCP_PORT:
                if port.status == "DOWN":
                    out(f"  P2 removed from agent {agent['host']}{note}; port reserved_dhcp_port, DOWN after "
                        f"{self.rt.time() - t:.1f}s")
                else:
                    out(f"  WARN P2 port still {port.status} after --down-timeout {self.opts.down_timeout:g}s "
                        "(agent handles updates in order; continuing with add)")
                return "P3"
        if port.device_id == agent["device_id"]:
            hosting = {a.id for a in self.ops.hosting_agents(net)}
            if agent["id"] in hosting:
                out(f"  P2 removed from agent {agent['host']}{note}; already re-added and re-adopted "
                    "(auto-schedule)")
                return "P4"
            self.fail(f"after remove the port still belongs to {agent['host']} but the agent does not host "
                      "the network")
        self.fail(self.adopted_reason(e, port.device_id))

    # ------------------------------------------------------------------ P3
    def p3(self, e: dict) -> None:
        agent = e["agent"]
        net = e["network_id"]
        hosting = {a.id: a for a in self.ops.hosting_agents(net)}
        foreign = sorted(set(hosting) - set(e["hosting_agents_before"]))
        if foreign:
            hosts = ", ".join(f"{hosting[a].host} ({a})" for a in foreign)
            self.fail(f"agent(s) {hosts} started hosting the network while {agent['host']} was removed "
                      f"(auto-schedule); not adding {agent['host']}; the reserved port may be adopted by them")
        note = ""
        try:
            self.ops.add_agent(agent["id"], net)
        except exceptions.ConflictException as exc:
            if agent["id"] in {a.id for a in self.ops.hosting_agents(net)}:
                note = " (409: already re-added by the scheduler)"
                e.setdefault(self.key, {})["add_409"] = True
            else:
                self.fail(f"add agent: {err_text(exc)}")
        except exceptions.NotFoundException as exc:
            self.fail(f"add agent: {err_text(exc)} (agent dead or admin-down?)")
        t = self.rt.time()
        self._added_ts[e["port_id"]] = t
        e.setdefault(self.key, {})["added_at"] = jmod.iso(t)
        self.set_step(e, "added", f"agent {agent['host']}{note}")
        self.save()
        out(f"  P3 added to agent {agent['host']}{note}")

    # ------------------------------------------------------------------ P4
    def p4(self, e: dict) -> None:
        agent = e["agent"]
        start = self.rt.time()
        deadline = start + self.opts.agent_timeout
        while True:
            bad, port = verify.api_state(self.ops, e, self.dst(e))
            if port is not None and port.device_id not in (agent["device_id"], RESERVED_DHCP_PORT):
                if self.other_agent(port.device_id, e["network_id"]):
                    self.fail(self.adopted_reason(e, port.device_id))
            if not bad:
                break
            if self.rt.time() >= deadline:
                self.fail(f"verify timeout after {self.opts.agent_timeout:g}s: " + "; ".join(bad))
            self.rt.sleep(verify.POLL_INTERVAL)
        t = self.rt.time()
        st = e.setdefault(self.key, {})
        st["active_at"] = jmod.iso(t)
        # the gap is only measured when remove happened in this run; on resume the old removed_at
        # would make "now - removed_at" look like a gap (lab COSM-2)
        removed = self._removed_ts.get(e["port_id"])
        added = self._added_ts.get(e["port_id"]) or start
        if removed:
            gap = round(t - removed, 1)
            st["gap_seconds"] = gap
            gap_txt = f"{gap:.1f}s"
            out(f"  P4 ACTIVE after {t - added:.1f}s (DHCP gap on {agent['host']}: {gap_txt} API-observed)")
        else:
            st["gap_seconds"] = None
            gap_txt = "not measured (removed in an earlier run)"
            out(f"  P4 ACTIVE after {t - added:.1f}s (DHCP gap on {agent['host']} not measured: agent removed in "
                f"an earlier run at {st.get('removed_at') or '?'})")
        if self.opts.verify_cmd:
            cmd = verify.render_verify_cmd(self.opts.verify_cmd, e, self.dst(e))
            rc = self.rt.run_cmd(cmd, self.opts.verify_timeout)
            st["verify_cmd_rc"] = rc
            if rc != 0:
                self.set_step(e, "applied_api_only", f"verify-cmd rc={rc}")
                self.save()
                self.fail(f"--verify-cmd exited {rc} (API says ACTIVE, data plane not confirmed): {cmd}")
            out(f"  verify-cmd rc=0: {cmd}")
        self.set_step(e, "applied", f"gap {gap_txt}")
        self.save()

    # ------------------------------------------------------------------ FAILED block
    def failed(self, e: dict, idx: int, total: int, reason: str) -> None:
        st = e.setdefault(self.key, {})
        st["error"] = display.redact(reason)
        self.journal.status = "apply_incomplete" if self.phase == "apply" else "rollback_incomplete"
        self.save()
        step = self.step(e) or "pending"
        port = None
        try:
            port = self.ops.get_port(e["port_id"])
        except Exception:  # noqa: BLE001 - best effort for the message
            port = None
        note = ""
        rerun_now = ""
        dst_ips = display.ips_text(verify.all_ips(self.dst(e)))
        src_ips = display.ips_text(verify.all_ips(self.src(e)))
        if step == "ip_updated":
            if port is not None and same_fixed(port.fixed_ips, self.dst(e)):
                note = (f" (fixed_ips already {dst_ips} in DB; dnsmasq on {e['agent']['host']} still serves "
                        f"{src_ips})")
                rerun_now = "  <- RERUN NOW"
            else:
                note = " (update not applied)"
        elif step == "removed":
            note = f" (agent {e['agent']['host']} removed from the network; its DHCP stopped until re-added)"
        elif step == "added":
            note = " (agent re-added; not verified)"
        elif step == "applied_api_only":
            note = " (API verified; --verify-cmd failed)"
        name = "rb " if self.phase == "rollback" else ""
        changed = [f["subnet_id"] for f in self.dst(e)
                   if not any(g == f for g in self.src(e))]
        subnets = ", ".join(display.name_and_id(e.get("subnet_names", {}).get(s), s) for s in changed) or "-"
        entries = getattr(self, "entries", None) or self.journal.data["ports"]
        done_key = "applied"
        applied = [x for x in entries if self.step(x) == done_key]
        pending = [x for x in entries if x is not e and self.step(x) is None
                   and not (self.phase == "apply" and x["apply"]["step"] == "skipped")]
        applied_txt = f"{len(applied)} port{'s' if len(applied) != 1 else ''}"
        for x in applied:
            applied_txt += (f"\n{x['port_id']}  {x['agent']['host']}  {v4_change(self.src(x), self.dst(x))}  "
                            "(ACTIVE)")
        title = (f"FAILED at {name}port {idx}/{total}  network={display.name_and_id(e.get('network_name'), e['network_id'])}"
                 f"  subnet={subnets}  port={e['port_id']}  agent={e['agent']['host']}")
        fields = [
            ("step", f"{RB_NAMES.get(step, step) if self.phase == 'rollback' else step}{note}{rerun_now}"),
            ("change", v4_change(self.src(e), self.dst(e))),
            ("reason", reason),
            ("applied" if self.phase == "apply" else "restored", applied_txt),
            ("not applied" if self.phase == "apply" else "not restored",
             f"{len(pending)} port{'s' if len(pending) != 1 else ''}  (pending)"),
            ("journal", self.journal.path),
            ("continue", f"{self.continue_cmd}     (same command; resumes automatically)"),
            ("rollback", self.rollback_cmd),
        ]
        if self.phase == "rollback":
            fields = [f for f in fields if f[0] != "rollback"]
        if st.get("add_409") and reason.startswith("verify timeout"):
            # the scheduler re-added the agent (409 on add) but it never adopted the port: cycle it by hand
            fields.insert(3, ("manual", f"openstack network agent remove network --dhcp {e['agent']['id']} "
                                        f"{e['network_id']} && openstack network agent add network --dhcp "
                                        f"{e['agent']['id']} {e['network_id']}"))
        display.print_failed(title, fields)
        for line in verify.manual_checks(e):
            out(f"  check       : {line}")
