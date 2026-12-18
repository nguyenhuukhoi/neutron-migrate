"""``neutron-migrate dhcp-move``: plan / apply / resume / rollback (DESIGN-V2)."""

from __future__ import annotations

import os
import ipaddress

from openstack import exceptions

from neutron_migrate import display, ipplan
from neutron_migrate import journal as jmod
from neutron_migrate.common import admin_required, check_auth, command_line, load_creds, same_fixed
from neutron_migrate.display import Issue, label, out
from neutron_migrate.dhcpmove import planner, preflight, selection, verify
from neutron_migrate.dhcpmove.engine import Engine
from neutron_migrate.dhcpmove.inventory import collect
from neutron_migrate.errors import (
    ApplyIncomplete,
    PreflightFailed,
    RollbackIncomplete,
    UsageError,
)
from neutron_migrate.neutron_ops import DHCP_AGENT_TYPE, RESERVED_DHCP_PORT
from neutron_migrate.rc import normalize_auth_url

TOOL = "dhcp-move"
PROG = "neutron-migrate"
# a journal is resumed when these selection values are equal and its networks are selected
IDENTITY_KEYS = ("auth_url", "cred_project_id", "exclude", "include_ipv6")


# ---------------------------------------------------------------------- helpers
def _connect(args, rt):
    creds = load_creds(args.src_rc, rt)
    ops = rt.make_ops(creds)
    check_auth(ops, "source cloud")  # F0
    try:  # F1
        agents = ops.agents(DHCP_AGENT_TYPE)
    except exceptions.ForbiddenException:
        raise PreflightFailed("admin credentials required on the source cloud (listing DHCP agents returned 403)") \
            from None
    if not agents:
        # non-admin users get a policy-filtered (empty) list instead of a 403 (lab OBS-DM-6)
        raise PreflightFailed("admin credentials required on the source cloud (GET /agents returned no DHCP agent: "
                              "the list is policy-filtered for non-admin users, or no neutron-dhcp-agent is "
                              "registered)")
    return creds, ops, agents


def _rollback_cmd(args, journal_path: str) -> str:
    argv = ["dhcp-move"]
    if args.src_rc:
        argv += ["--src-rc", args.src_rc]
    argv += ["--rollback", journal_path, "-y"]
    return command_line(PROG, argv)


def _plan_rows(entries: list[dict], current: dict | None = None, step_col: bool = False) -> list[list[str]]:
    rows = []
    for e in entries:
        after = {}
        for f in e["after"]:
            after.setdefault(f["subnet_id"], []).append(f["ip_address"])
        live = current.get(e["port_id"]) if current is not None else None
        src = e["before"] if not step_col else e["after"]
        dst = e["after"] if not step_col else e["before"]
        dst_by_sub: dict[str, list[str]] = {}
        for f in dst:
            dst_by_sub.setdefault(f["subnet_id"], []).append(f["ip_address"])
        seen: dict[str, int] = {}
        for f in src:
            sid = f["subnet_id"]
            if verify.all_ips([f]) == []:
                continue
            k = seen.get(sid, 0)
            seen[sid] = k + 1
            targets = dst_by_sub.get(sid, [])
            target = targets[k] if k < len(targets) else "-"
            cur = f["ip_address"]
            if current is not None:
                if live is None:
                    cur = "(port gone)"
                else:
                    cur_list = [g["ip_address"] for g in live.fixed_ips if g["subnet_id"] == sid]
                    cur = cur_list[k] if k < len(cur_list) else "-"
            row = [
                e.get("project_name") or e.get("project_id") or "-",
                label(e.get("network_name"), e["network_id"]),
                label(e.get("subnet_names", {}).get(sid), sid),
                label(e.get("port_name"), e["port_id"]),
                e["agent"]["host"],
                cur,
                "(no change)" if target in (f["ip_address"], cur) else target,
            ]
            if step_col:
                row.append(f"{e['apply']['step']}/{e.get('rollback', {}).get('step') or '-'}")
            else:
                row.append(e.get("why_not_last", {}).get(sid, "-"))
            rows.append(row)
    return rows


PLAN_HEADERS = ("PROJECT", "NETWORK", "SUBNET", "PORT", "AGENT", "CURRENT IP", "TARGET IP", "WHY NOT LAST IP")


def print_plan(entries: list[dict], issues: list[Issue]) -> None:
    out()
    out("PLAN")
    display.table(PLAN_HEADERS, _plan_rows(entries))
    changing = sum(1 for e in entries if e["apply"]["step"] != "skipped")
    skipped = len(entries) - changing
    warns = sum(1 for i in issues if i.level == "WARN")
    out(f"PLAN: {changing} ports to change, {skipped} skipped, {warns} warnings")


def _selection_key(creds, ops, sel, exclude_values) -> dict:
    return {
        "auth_url": normalize_auth_url(creds.auth_url),
        "cred_project_id": ops.current_project_id(),
        "project_ids": sorted(sel.project_ids),
        "network_ids": sel.network_ids,
        "exclude": ipplan.exclude_text(exclude_values),
    }


# ---------------------------------------------------------------------- apply / dry-run
def run(args, rt, argv: list[str]) -> int:
    with admin_required("the source cloud"):
        return _run(args, rt, argv)


def _run(args, rt, argv: list[str]) -> int:
    if args.rollback:
        return run_rollback(args, rt)
    if not args.project and not args.network:
        raise UsageError("select networks with --project and/or --network")
    try:
        exclude = ipplan.parse_exclude(args.exclude)
    except ValueError as exc:
        raise UsageError(str(exc)) from None

    creds, ops, agents = _connect(args, rt)
    mode = "dry-run" if args.dry_run else "apply"
    out(f"dhcp-move  cloud={creds.auth_url}  user={creds.username}  project={creds.project}  mode={mode}")

    sel = selection.resolve(ops, args.project, args.network)
    if any(i.is_error for i in sel.issues):
        display.print_issues(sel.issues)
        raise PreflightFailed("selection failed; nothing changed")
    key = _selection_key(creds, ops, sel, args.exclude)
    key["include_ipv6"] = True if args.include_ipv6 else None

    lock = jmod.Lock(args.journal_dir)
    if not args.dry_run:
        lock.acquire()
    try:
        resumable, conflicts = jmod.find_resumable(args.journal_dir, TOOL, key, IDENTITY_KEYS)
        if resumable is not None and resumable.data.get("owner"):  # a net-sync child: net-sync resumes it
            conflicts = [resumable] + conflicts
            resumable = None
        if conflicts:  # F15
            issues = sel.issues + [Issue("ERROR", f"incomplete journal touches the same network(s): {j.path} "
                                                  f"({j.status}); "
                                                  + (f"rerun the net-sync command of {j.data['owner']}"
                                                     if j.data.get("owner") else "rerun its exact command")
                                                  + " or roll it back")
                                   for j in conflicts]
            display.print_issues(issues)
            raise PreflightFailed("another transaction is incomplete; nothing changed")
        if resumable is not None:
            return _resume(args, rt, ops, agents, sel, resumable, exclude, argv)
        return _fresh(args, rt, ops, agents, sel, key, creds, exclude, argv)
    finally:
        lock.release()


def _fresh(args, rt, ops, agents, sel, key, creds, exclude, argv) -> int:
    issues = list(sel.issues) + preflight.agent_hostname_issues(agents)
    entries: list[dict] = []
    invs = []
    for net in sel.networks:
        inv = collect(ops, net)
        invs.append(inv)
        net_entries = planner.plan_network(inv, agents, exclude, sel.project_name(net.project_id), issues,
                                           include_ipv6=args.include_ipv6)
        entries.extend(net_entries)
        issues.extend(preflight.check_network(inv, agents, net_entries, rt.time(),
                                              max_age=args.heartbeat_max_age))
    if any(i.is_error for i in issues):
        print_plan(entries, issues)
        display.print_issues(issues)
        raise PreflightFailed("preflight found errors; nothing changed")

    changing = [e for e in entries if e["apply"]["step"] != "skipped"]
    if not changing:
        print_plan(entries, issues)  # always show the plan with WHY NOT LAST IP (review F6)
        display.print_issues(issues)
        out()
        out("No IP changes planned (every DHCP port is already at its target).")
        return 0
    print_plan(entries, issues)
    display.print_issues(issues)
    if args.dry_run:
        out()
        for inv in invs:
            for line in preflight.impact_lines(inv, entries):
                out(line)
        out()
        out("DRY-RUN: nothing changed. Apply with the same command and -y instead of --dry-run.")
        return 0

    j = jmod.Journal.new(args.journal_dir, TOOL, {
        "cloud": creds.public_info(),
        "status": "in_progress",
        "selection": key,
        "ports": entries,
    }, clock=rt.time)
    out()
    out(f"journal: {j.path}")
    return _execute(args, rt, ops, agents, j, argv)


def _execute(args, rt, ops, agents, j, argv) -> int:
    engine = Engine(ops, rt, j, phase="apply", agents=agents, opts=args,
                    continue_cmd=command_line(PROG, argv), rollback_cmd=_rollback_cmd(args, j.path))
    ok = engine.run(j.data["ports"])
    if not ok:
        raise ApplyIncomplete(f"apply incomplete; journal {j.path}")
    j.status = "applied"
    j.save()
    out()
    out(f"APPLIED: {sum(1 for e in j.data['ports'] if e['apply']['step'] == 'applied')} ports; journal {j.path}")
    out(f"rollback: {_rollback_cmd(args, j.path)}")
    _print_manual_checks(j.data["ports"])
    return 0


def _print_manual_checks(entries: list[dict]) -> None:
    """Data-plane checks the API cannot prove (DESIGN-V2 §4.2), always printed."""
    seen = set()
    lines = []
    for e in entries:
        k = (e["network_id"], e["agent"]["host"])
        if e["apply"]["step"] == "skipped" or k in seen:
            continue
        seen.add(k)
        lines.extend(verify.manual_checks(e))
    if lines:
        out("manual data-plane checks:")
        for line in lines:
            out(f"  {line}")


def _resume(args, rt, ops, agents, sel, j, exclude, argv) -> int:
    out(f"RESUMING journal {j.path} (status {j.status}, created {j.data.get('created_at')})")
    entries = j.data["ports"]
    owned = {e["port_id"] for e in entries if e["apply"]["step"] not in ("pending", "skipped")}
    issues = list(sel.issues) + preflight.agent_hostname_issues(agents)
    current = {}
    by_net = {}
    for e in entries:
        by_net.setdefault(e["network_id"], []).append(e)
    journal_nets = set(j.data["selection"].get("network_ids") or by_net)
    later = [n for n in sel.networks if n.id not in journal_nets]
    if later:
        issues.append(Issue("INFO", "not in the resumed journal, left for the next run: "
                                    + ", ".join(display.name_and_id(n.name, n.id) for n in later)))
    for net in [n for n in sel.networks if n.id in journal_nets]:
        inv = collect(ops, net)
        net_entries = by_net.get(net.id, [])
        todo = [e for e in net_entries if e["apply"]["step"] == "pending"]
        if todo:
            planner.replan_entries(inv, entries, todo, exclude, issues, include_ipv6=args.include_ipv6)
            for e in todo:
                if same_fixed(e["before"], e["after"]):
                    e["apply"]["step"] = "skipped"
        issues.extend(preflight.check_network(inv, agents, net_entries, rt.time(), owned_ports=owned,
                                              max_age=args.heartbeat_max_age))
        for p in inv.ports:
            current[p.id] = p
    for e in entries:
        current.setdefault(e["port_id"], None)
    out()
    out("RESUME PLAN")
    headers = PLAN_HEADERS[:-1] + ("STEP",)
    rows = []
    for e in entries:
        for r in _plan_rows([e], current=current):
            rows.append(r[:-1] + [e["apply"]["step"]])
    display.table(headers, rows)
    display.print_issues(issues)
    if any(i.is_error for i in issues):
        raise PreflightFailed("preflight found errors; nothing changed")
    if args.dry_run:
        out()
        out("DRY-RUN: nothing changed. Run the same command with -y to continue this journal.")
        return 0
    j.status = "in_progress"
    j.save()
    return _execute(args, rt, ops, agents, j, argv)


# ---------------------------------------------------------------------- rollback
def run_rollback(args, rt) -> int:
    if args.project or args.network or args.exclude:
        raise UsageError("--rollback cannot be combined with --project/--network/--exclude")
    path = jmod.resolve_journal_path(args.rollback, args.journal_dir)
    j = jmod.Journal.load(path, TOOL, clock=rt.time)  # M7: before any connection
    creds, ops, agents = _connect(args, rt)
    if normalize_auth_url(creds.auth_url) != normalize_auth_url((j.data.get("cloud") or {}).get("auth_url", "")):
        raise PreflightFailed(f"journal {path} belongs to cloud {j.data.get('cloud', {}).get('auth_url')}, "
                              f"credentials point to {creds.auth_url}")
    mode = "dry-run" if args.dry_run else "apply"
    out(f"dhcp-move ROLLBACK  journal={path}  cloud={creds.auth_url}  mode={mode}")
    entries = [e for e in reversed(j.data["ports"]) if e["apply"]["step"] in planner.ROLLBACKABLE]
    if not entries:
        out("Nothing to roll back (no port was changed by this journal).")
        return 0

    current = {e["port_id"]: ops.get_port(e["port_id"]) for e in entries}  # M6: live CURRENT
    out()
    out("ROLLBACK PLAN")
    headers = ("PROJECT", "NETWORK", "SUBNET", "PORT", "AGENT", "CURRENT IP", "TARGET IP", "STEP")
    display.table(headers, _plan_rows(entries, current=current, step_col=True))

    issues: list[Issue] = preflight.agent_hostname_issues(agents)
    by_agent = {a.id: a for a in agents}
    owned = {e["port_id"] for e in j.data["ports"]}
    for net_id in sorted({e["network_id"] for e in entries}):
        net = ops.get_network(net_id)
        if net is None:
            issues.append(Issue("ERROR", "network no longer exists", network=net_id))
            continue
        nl = label(net.name, net.id)
        if not net.admin_state_up:
            issues.append(Issue("ERROR", "network admin_state_up=False", network=nl))
        ports = ops.ports_of(net_id)
        for p in ports:
            if p.device_id == RESERVED_DHCP_PORT and p.id not in owned:
                issues.append(Issue("ERROR", "stale reserved_dhcp_port not created by this journal", network=nl,
                                    port=p.id))
        for e in [x for x in entries if x["network_id"] == net_id]:
            if (e.get("rollback") or {}).get("step") == "restored":
                continue
            problem = preflight.agent_problem(by_agent.get(e["agent"]["id"]), rt.time(), args.heartbeat_max_age)
            if problem:
                issues.append(Issue("ERROR", problem, network=nl, port=e["port_id"]))
            for f in verify.all_ips(e["before"]):
                users = [p for p in ports if p.id != e["port_id"]
                         and (any(g["ip_address"] == f for g in p.fixed_ips) or
                              any(ipaddress.ip_address(f) in ipaddress.ip_network(pair["ip_address"], strict=False)
                                  for pair in (p.allowed_address_pairs or [])))]
                for u in users:
                    issues.append(Issue("ERROR", f"rollback target {f} is now claimed by port "
                                                 f"{label(u.name, u.id)} ({u.device_owner})", network=nl,
                                        port=e["port_id"]))
    display.print_issues(issues)
    if any(i.is_error for i in issues):
        raise PreflightFailed("rollback preflight found errors; nothing changed")
    if args.dry_run:
        out()
        out("DRY-RUN: nothing changed. Roll back with the same command and -y.")
        return 0

    lock = jmod.Lock(os.path.dirname(os.path.abspath(path)))
    lock.acquire()
    try:
        cmd = _rollback_cmd(args, path)
        engine = Engine(ops, rt, j, phase="rollback", agents=agents, opts=args, continue_cmd=cmd,
                        rollback_cmd=cmd)
        ok = engine.run(entries)
        if not ok:
            raise RollbackIncomplete(f"rollback incomplete; journal {path}")
        j.status = "rolled_back"
        j.save()
        out()
        out(f"ROLLED BACK: {len(entries)} ports; journal {path}")
        _print_manual_checks(entries)
        return 0
    finally:
        lock.release()
