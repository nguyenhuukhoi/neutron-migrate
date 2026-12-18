"""DHCP relocation step run by ``net-sync`` before it creates anything (DESIGN-NETSYNC-DHCPMOVE).

Only networks that net-sync will create are relocated (D2: a network that already exists on
dest is skipped entirely). The relocation reuses the dhcp-move planner, preflight and engine and
records its progress in a normal dhcp-move journal (the "child"), whose ``owner`` is the
net-sync journal (the "master"). The master keeps ``phase`` and ``dhcp_move_journal``.
"""

from __future__ import annotations

import os

from neutron_migrate import display
from neutron_migrate import journal as jmod
from neutron_migrate.common import same_fixed
from neutron_migrate.display import Issue, out
from neutron_migrate.dhcpmove import planner as dplanner
from neutron_migrate.dhcpmove import preflight as dpreflight
from neutron_migrate.dhcpmove.engine import Engine
from neutron_migrate.dhcpmove.inventory import collect
from neutron_migrate.errors import ApplyIncomplete
from neutron_migrate.neutron_ops import DHCP_AGENT_TYPE
from neutron_migrate.rc import normalize_auth_url

DHCP_TOOL = "dhcp-move"
PHASE_DHCP = "dhcp_move"
PHASE_CREATE = "create"


def incomplete_dhcp_journals(directory: str) -> list[jmod.Journal]:
    """Every dhcp-move journal in ``directory`` that is not finished (apply or rollback)."""
    found = []
    if not os.path.isdir(directory):
        return found
    for name in sorted(os.listdir(directory)):
        if not (name.startswith(f"{DHCP_TOOL}-") and name.endswith(".json")):
            continue
        try:
            j = jmod.Journal.load(os.path.join(directory, name), DHCP_TOOL)
        except Exception:  # noqa: BLE001 - unreadable journals are reported by dhcp-move itself
            continue
        if j.status in jmod.INCOMPLETE_ANY:
            found.append(j)
    return found


def _same_path(a: str | None, b: str | None) -> bool:
    return bool(a and b) and os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def find_child(master: jmod.Journal | None, directory: str) -> jmod.Journal | None:
    """The master's child journal: the recorded path, or an orphan whose owner is the master
    (crash between writing the child and recording its path)."""
    if master is None:
        return None
    path = master.data.get("dhcp_move_journal")
    if path:
        return jmod.Journal.load(path, DHCP_TOOL)
    for j in incomplete_dhcp_journals(directory):
        if _same_path(j.data.get("owner"), master.path):
            master.data["dhcp_move_journal"] = j.path
            return j
    return None


class _FilteredIssues(list):
    """A list proxy that forwards appended issues to ``target`` except IPv6-out-of-scope notes."""

    def __init__(self, target: list):
        super().__init__()
        self.target = target

    def append(self, issue) -> None:  # noqa: D401
        if not issue.reason.startswith("IPv6 out of scope"):
            self.target.append(issue)

    def extend(self, issues) -> None:
        for i in issues:
            self.append(i)


class DhcpPhase:
    def __init__(self, src_ops, src_creds, rt, args, exclude, sel, master: jmod.Journal | None):
        self.ops = src_ops
        self.creds = src_creds
        self.rt = rt
        self.args = args
        self.exclude = exclude
        self.sel = sel
        self.master = master
        self.done = bool(master and master.data.get("phase") not in (None, PHASE_DHCP))
        self.child = None if self.done else find_child(master, args.journal_dir)
        self.agents = [] if self.done else src_ops.agents(DHCP_AGENT_TYPE)
        self.issues: list[Issue] = [] if self.done else dpreflight.agent_hostname_issues(self.agents)
        self.entries: list[dict] = []
        self.network_ids: list[str] = []
        self._conflicts()

    # ------------------------------------------------------------------ plan
    def _conflicts(self) -> None:
        """Another incomplete dhcp-move journal (standalone, or a child of another net-sync run)
        on a selected network: stop, as dhcp-move F15 does."""
        wanted = set(self.sel.network_ids)
        for j in incomplete_dhcp_journals(self.args.journal_dir):
            if self.child is not None and _same_path(j.path, self.child.path):
                continue
            nets = set((j.data.get("selection") or {}).get("network_ids") or [])
            if nets & wanted:
                owner = j.data.get("owner")
                how = f"rerun the net-sync command of {owner}" if owner else "rerun its exact dhcp-move command"
                self.issues.append(Issue("ERROR", f"incomplete dhcp-move journal touches the same source network(s): "
                                                  f"{j.path} ({j.status}); {how} or roll it back"))

    def plan(self, net, action: str) -> list[dict]:
        """Planner hook: DHCP entries for a network net-sync will create."""
        if self.done:
            return []
        inv = collect(self.ops, net)
        child_ports = self.child.data["ports"] if self.child is not None else []
        mine = [e for e in child_ports if e["network_id"] == net.id]
        if mine:
            todo = [e for e in mine if e["apply"]["step"] == "pending"]
            if todo:
                dplanner.replan_entries(inv, child_ports, todo, self.exclude, self._issues_sink(),
                                        include_ipv6=False)
                for e in todo:
                    if same_fixed(e["before"], e["after"]):
                        e["apply"]["step"] = "skipped"
            owned = {e["port_id"] for e in child_ports if e["apply"]["step"] not in ("pending", "skipped")}
            entries = mine
        else:
            owned = set()
            entries = dplanner.plan_network(inv, self.agents, self.exclude, self.sel.project_name(net.project_id),
                                            self._issues_sink(), include_ipv6=False)
        self.issues.extend(dpreflight.check_network(inv, self.agents, entries, self.rt.time(), owned_ports=owned,
                                                    max_age=self.args.heartbeat_max_age))
        self.entries.extend(entries)
        self.network_ids.append(net.id)
        return entries

    def _issues_sink(self) -> list[Issue]:
        """IPv4 only (the relocation exists for the IPv4 metadata IP; dest IPv6 pools are empty):
        the dhcp-move 'IPv6 out of scope' WARN would only repeat net-sync's own IPv6 lines."""
        sink = _FilteredIssues(self.issues)
        return sink

    def changing(self) -> list[dict]:
        return [e for e in self.entries if e["apply"]["step"] != "skipped"]

    def print_plan(self) -> None:
        from neutron_migrate.dhcpmove.command import PLAN_HEADERS, _plan_rows

        out()
        if self.done:
            out("DHCP-MOVE PLAN: done in an earlier run of this journal")
            return
        out("DHCP-MOVE PLAN (source, networks to create)" + (f"  resuming {self.child.path}" if self.child else ""))
        display.table(PLAN_HEADERS, _plan_rows(self.entries))
        moving = [e for e in self.changing() if e["apply"]["step"] == "pending"]
        out(f"DHCP-MOVE: {len(moving)} ports to change, {len(self.entries) - len(self.changing())} skipped")

    # ------------------------------------------------------------------ apply
    def apply(self, master: jmod.Journal, continue_cmd: str, rollback_cmd: str) -> None:
        """A1: relocate, then mark the master ready for the create phase."""
        if self.done:
            return
        master.data["phase"] = PHASE_DHCP
        master.save()
        if self.child is None and self.changing():
            self.child = jmod.Journal.new(self.args.journal_dir, DHCP_TOOL, {
                "cloud": self.creds.public_info(),
                "status": "in_progress",
                "owner": master.path,
                "selection": {
                    "auth_url": normalize_auth_url(self.creds.auth_url),
                    "cred_project_id": self.ops.current_project_id(),
                    "project_ids": sorted(self.sel.project_ids),
                    "network_ids": sorted(self.network_ids),
                    "exclude": master.data["selection"].get("exclude"),
                    "include_ipv6": master.data["selection"].get("include_ipv6"),
                },
                "ports": self.entries,
            }, clock=self.rt.time)
            master.data["dhcp_move_journal"] = self.child.path
            master.save()
        if self.child is not None:
            out()
            out(f"DHCP-MOVE journal: {self.child.path}")
            if self.child.status != "applied":
                self.child.status = "in_progress"
                self.child.save()
                engine = Engine(self.ops, self.rt, self.child, phase="apply", agents=self.agents, opts=self.args,
                                continue_cmd=continue_cmd, rollback_cmd=rollback_cmd)
                if not engine.run(self.child.data["ports"]):
                    master.status = "apply_incomplete"
                    master.save()
                    raise ApplyIncomplete(f"DHCP relocation incomplete; journal {master.path}")
                self.child.status = "applied"
                self.child.save()
            moved = sum(1 for e in self.child.data["ports"] if e["apply"]["step"] in ("applied", "applied_api_only"))
            out(f"DHCP-MOVE done: {moved} ports at their target")
        master.data["phase"] = PHASE_CREATE
        master.save()
