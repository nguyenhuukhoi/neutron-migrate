"""``neutron-migrate net-sync``: plan / apply / resume / rollback (DESIGN-NETSYNC)."""

from __future__ import annotations

import argparse
import os

from openstack import exceptions

from neutron_migrate import display, ipplan
from neutron_migrate import journal as jmod
from neutron_migrate.common import admin_required, check_auth, command_line, err_text, load_creds
from neutron_migrate.display import Issue, label, out
from neutron_migrate.dhcpmove import selection
from neutron_migrate.errors import (
    ApplyIncomplete,
    PreflightFailed,
    RollbackIncomplete,
    UsageError,
)
from neutron_migrate.netsync import mapping as mapping_mod
from neutron_migrate.netsync import match as match_mod
from neutron_migrate.netsync import planner
from neutron_migrate.netsync import quota as quota_mod
from neutron_migrate.netsync.dhcp_phase import DhcpPhase, find_child
from neutron_migrate.netsync.engine import SyncEngine, manual_checks
from neutron_migrate.rc import normalize_auth_url

TOOL = "net-sync"
PROG = "neutron-migrate"
IDENTITY_KEYS = ("src_auth_url", "src_cred_project_id", "dst_auth_url", "dst_cred_project_id", "exclude",
                 "metadata_skip_first", "dst_physnet", "project_map_sha256", "include_ipv6", "auto_quota")
ROLLBACK_ALLOWED_OWNERS = ("network:distributed", "network:dhcp")

PLAN_HEADERS = ("SRC PROJECT -> DST PROJECT", "NETWORK", "VLAN", "MTU", "ACTION", "SUBNET", "CIDR", "DHCP",
                "SRC POOLS", "DST POOL", "METADATA IP", "WHY NOT FIRST IP")


def _admin(ops, label_: str) -> list:
    """P1: admin on that cloud. A 403 or an empty agent list (policy-filtered for non-admin users, lab
    OBS-NS6) both mean "not admin"; the agent list is returned for P2 so no dependent WARN is
    computed from a filtered list."""
    try:
        agents = ops.agents()
    except exceptions.ForbiddenException:
        raise PreflightFailed(f"admin credentials required on the {label_} (listing agents returned 403)") from None
    if not agents:
        raise PreflightFailed(f"admin credentials required on the {label_} (GET /agents returned an empty list: "
                              "policy-filtered for non-admin users)")
    return agents


def _rollback_cmd(args, path: str) -> str:
    argv = ["net-sync"]
    if args.src_rc:
        argv += ["--src-rc", args.src_rc]
    argv += ["--dst-rc", args.dst_rc, "--rollback", path, "-y"]
    return command_line(PROG, argv)


def plan_rows(entries: list[dict]) -> list[list[str]]:
    rows = []
    for e in entries:
        s = e["src"]
        proj = f"{e.get('src_project_name') or s['project_id']} -> {e.get('dst_project_name') or '?'}"
        vlan = str(s["vlan"]) if s["type"] == "vlan" else (s["type"] or "-")
        action = {"create": "create", "skip": "skip (match)", "resume": "resume", "error": "error"}.get(
            e["action"], e["action"])
        for se in e["subnets"]:
            if e["action"] == "skip":
                meta = f"{se['metadata_ip_actual'] or '-'} (existing)"
                dpool = f"[{planner.pools_text(se.get('dst_pools'))}]" if se.get('dst_pools') else "[]"
            else:
                meta = se["metadata_ip"] or "-"
                dpool = (f"[{se['metadata_ip']}]" if se["metadata_ip"] and se["enable_dhcp"]
                         else "[] (explicit IP / autoconf)")
            rows.append([proj, label(s["name"], s["id"]), vlan, str(s["mtu"] or "-"), action,
                         label(se["name"], se["src_id"]), se["cidr"], "yes" if se["enable_dhcp"] else "no",
                         planner.pools_text(se["pools_src"]), dpool, meta, se["why_not_first"] or "-"])
    return rows


def print_plan(entries, extra_rows, issues, title="PLAN") -> None:
    out()
    out(title)
    display.table(PLAN_HEADERS, plan_rows(entries) + extra_rows)
    create = sum(1 for e in entries if e["action"] == "create")
    skip = sum(1 for e in entries if e["action"] == "skip")
    out(f"PLAN: {create} networks to create, {skip} matched (skip), "
        f"{sum(1 for i in issues if i.level == 'WARN')} warnings")


def _connect_both(args, rt):
    src_creds = load_creds(args.src_rc, rt)
    dst_creds = load_creds(args.dst_rc, rt)
    if normalize_auth_url(src_creds.auth_url) == normalize_auth_url(dst_creds.auth_url):  # P0
        raise PreflightFailed(f"source and dest OS_AUTH_URL are the same cloud ({src_creds.auth_url})")
    src_ops = rt.make_ops(src_creds)
    dst_ops = rt.make_ops(dst_creds)
    check_auth(src_ops, "source cloud")
    check_auth(dst_ops, "dest cloud")
    _admin(src_ops, "source cloud")  # P1
    dst_agents = _admin(dst_ops, "dest cloud")
    return src_creds, dst_creds, src_ops, dst_ops, dst_agents


def run(args, rt, argv: list[str]) -> int:
    with admin_required("the source and dest clouds"):
        return _run(args, rt, argv)


def _run(args, rt, argv: list[str]) -> int:
    if args.rollback:
        return run_rollback(args, rt)
    if not args.project and not args.network:
        raise UsageError("select source networks with --project and/or --network")
    try:
        exclude = ipplan.parse_exclude(args.exclude)
    except ValueError as exc:
        raise UsageError(str(exc)) from None
    project_map, map_sha = mapping_mod.load_map(args.project_map)

    src_creds, dst_creds, src_ops, dst_ops, dst_agents = _connect_both(args, rt)
    mode = "dry-run" if args.dry_run else "apply"
    out(f"net-sync  src={src_creds.auth_url}  dst={dst_creds.auth_url}  dst-physnet={args.dst_physnet}  mode={mode}")

    issues: list[Issue] = planner.ovn_agent_issues(dst_agents)  # P2 (list known to be unfiltered)
    sel = selection.resolve(src_ops, args.project, args.network)  # P3
    if any(i.is_error for i in sel.issues):
        display.print_issues(sel.issues, with_port=False)
        raise PreflightFailed("selection failed; nothing changed")
    issues.extend(sel.issues)
    key = {
        "src_auth_url": normalize_auth_url(src_creds.auth_url),
        "src_cred_project_id": src_ops.current_project_id(),
        "dst_auth_url": normalize_auth_url(dst_creds.auth_url),
        "dst_cred_project_id": dst_ops.current_project_id(),
        "project_ids": sorted(sel.project_ids),
        "network_ids": sel.network_ids,
        "project_map_sha256": map_sha,
        "metadata_skip_first": args.metadata_skip_first,
        "exclude": ipplan.exclude_text(args.exclude),
        "dst_physnet": args.dst_physnet,
        "include_ipv6": True if args.include_ipv6 else None,
        "auto_quota": True if args.auto_quota else None,
    }

    lock = jmod.Lock(args.journal_dir)
    if not args.dry_run:
        lock.acquire()
    try:
        resumable, conflicts = jmod.find_resumable(args.journal_dir, TOOL, key, IDENTITY_KEYS)
        if conflicts:  # P10
            issues += [Issue("ERROR", f"incomplete journal touches the same source network(s): {j.path} "
                                      f"({j.status}); rerun its exact command or roll it back") for j in conflicts]
            display.print_issues(issues, with_port=False)
            raise PreflightFailed("another transaction is incomplete; nothing changed")
        plan_sel = sel
        if resumable is not None:
            out(f"RESUMING journal {resumable.path} (status {resumable.status}, created "
                f"{resumable.data.get('created_at')})")
            jnets = set(resumable.data["selection"].get("network_ids") or [])
            later = [n for n in sel.networks if n.id not in jnets]
            if later:
                issues.append(Issue("INFO", "not in the resumed journal, left for the next run: "
                                            + ", ".join(display.name_and_id(n.name, n.id) for n in later)))
            plan_sel = selection.Selection(project_ids=sel.project_ids, project_names=sel.project_names,
                                           networks=[n for n in sel.networks if n.id in jnets])
        dhcp = DhcpPhase(src_ops, src_creds, rt, args, exclude, plan_sel, resumable)
        entries, plan_issues, extra = planner.plan(
            src_ops, dst_ops, plan_sel, dst_physnet=args.dst_physnet, skip_first=args.metadata_skip_first,
            exclude=exclude, project_map=project_map, journal=resumable, include_ipv6=args.include_ipv6,
            auto_quota=args.auto_quota, dhcp_planner=dhcp.plan)
        issues.extend(dhcp.issues)
        issues.extend(plan_issues)
        if resumable is not None:
            entries = _merge_resume(resumable, entries)
        dhcp.print_plan()
        print_plan(entries, extra, issues, "RESUME PLAN" if resumable else "PLAN")
        display.print_issues(issues, with_port=False)
        if any(i.is_error for i in issues):
            raise PreflightFailed("preflight found errors; nothing changed")
        todo = [e for e in entries if e["apply"]["step"] not in ("skipped", "done")]
        if not todo and resumable is None:
            out()
            out("Nothing to create (every selected network already matches on dest).")
            return 0
        if args.dry_run:
            out()
            out("DRY-RUN: nothing changed. Apply with the same command and -y instead of --dry-run.")
            return 0
        if resumable is None:
            j = jmod.Journal.new(args.journal_dir, TOOL, {
                "src": src_creds.public_info(),
                "dst": dst_creds.public_info(),
                "status": "in_progress",
                "selection": key,
                "project_map_resolved": {e["src"]["project_id"]: e["dst"]["project_id"] for e in entries},
                "networks": entries,
                "quota_changes": {},
                "phase": None,
                "dhcp_move_journal": None,
            }, clock=rt.time)
        else:
            j = resumable
            j.data["networks"] = entries
            j.status = "in_progress"
            j.save()
        out()
        out(f"journal: {j.path}")
        if args.auto_quota:
            try:
                quota_mod.raise_needed(dst_ops, j)
            except quota_mod.QuotaError as exc:
                pending = quota_mod.restore(dst_ops, j)
                created = any(n.get("dst", {}).get("id") for n in j.data["networks"])
                j.status = "rollback_incomplete" if pending and not created else ("apply_incomplete" if created else "aborted")
                j.save()
                for message in pending:
                    out(f"  WARN quota restore pending: {message}")
                raise PreflightFailed(f"{exc}; no network was created; journal {j.path}") from None
        try:
            dhcp.apply(j, continue_cmd=command_line(PROG, argv), rollback_cmd=_rollback_cmd(args, j.path))
        except ApplyIncomplete:
            for message in quota_mod.restore(dst_ops, j):
                out(f"  WARN quota restore pending: {message}")
            raise
        engine = SyncEngine(src_ops, dst_ops, rt, j, dst_physnet=args.dst_physnet,
                            skip_first=args.metadata_skip_first, exclude=exclude,
                            continue_cmd=command_line(PROG, argv), rollback_cmd=_rollback_cmd(args, j.path))
        try:
            ok = engine.run(j.data["networks"])
        except Exception:
            j.status = "apply_incomplete"
            j.save()
            for message in quota_mod.restore(dst_ops, j):
                out(f"  WARN quota restore pending: {message}")
            raise
        if not ok:
            pending = quota_mod.restore(dst_ops, j)
            for message in pending:
                out(f"  WARN quota restore pending: {message}")
            if engine.aborted:
                if pending:
                    j.status = "rollback_incomplete"
                    j.save()
                    raise RollbackIncomplete(f"quota restore incomplete; rerun rollback with journal {j.path}")
                raise PreflightFailed("dest rejected the create before anything was created; nothing changed")
            raise ApplyIncomplete(f"apply incomplete; journal {j.path}")
        j.status = "applied"
        j.data["phase"] = "done"
        j.save()
        out()
        out(f"APPLIED: journal {j.path}")
        out(f"rollback: {_rollback_cmd(args, j.path)}")
        checks = manual_checks(j.data["networks"])
        if checks:
            out("manual checks on dest:")
            for line in checks:
                out(f"  {line}")
        return 0
    finally:
        lock.release()


def _merge_resume(j: jmod.Journal, fresh: list[dict]) -> list[dict]:
    """Keep started journal entries as they are; pending ones take the fresh plan."""
    by_src = {e["src"]["id"]: e for e in fresh}
    merged = []
    for old in j.data["networks"]:
        if old["apply"]["step"] == "pending" and old["src"]["id"] in by_src:
            merged.append(by_src[old["src"]["id"]])
        else:
            merged.append(old)
    return merged


# ---------------------------------------------------------------------- rollback
def run_rollback(args, rt) -> int:
    """Dest first (existing), then the DHCP relocation of the child journal, if any (§7)."""
    rc = _rollback_dest(args, rt)
    path = jmod.resolve_journal_path(args.rollback, args.journal_dir)
    master = jmod.Journal.load(path, TOOL, clock=rt.time)
    child = find_child(master, os.path.dirname(os.path.abspath(path)))
    if child is None:
        return rc
    if master.data.get("dhcp_move_journal") != child.path:
        master.data["dhcp_move_journal"] = child.path
        master.save()
    from neutron_migrate.dhcpmove import command as dcommand

    out()
    out(f"source DHCP relocation: rolling back {child.path}")
    child_args = argparse.Namespace(**{**vars(args), "rollback": child.path, "project": [], "network": [],
                                       "exclude": []})
    return dcommand.run_rollback(child_args, rt)


def _rollback_dest(args, rt) -> int:
    if args.project or args.network or args.exclude or args.project_map:
        raise UsageError("--rollback cannot be combined with --project/--network/--exclude/--project-map")
    path = jmod.resolve_journal_path(args.rollback, args.journal_dir)
    j = jmod.Journal.load(path, TOOL, clock=rt.time)  # before any connection
    dst_creds = load_creds(args.dst_rc, rt)
    if normalize_auth_url(dst_creds.auth_url) != normalize_auth_url((j.data.get("dst") or {}).get("auth_url", "")):
        raise PreflightFailed(f"journal {path} belongs to dest {j.data.get('dst', {}).get('auth_url')}, --dst-rc "
                              f"points to {dst_creds.auth_url}")
    dst_ops = rt.make_ops(dst_creds)
    check_auth(dst_ops, "dest cloud")
    _admin(dst_ops, "dest cloud")
    mode = "dry-run" if args.dry_run else "apply"
    out(f"net-sync ROLLBACK  journal={path}  dst={dst_creds.auth_url}  mode={mode}")

    entries = list(reversed(j.data["networks"]))
    rows, issues = [], []
    for n in entries:
        verdict = _rollback_verdict(dst_ops, n, j)
        rows.append([label(n["src"]["name"], n["src"]["id"]), match_mod.vlan_text_from(n), verdict["dst_id"] or "-",
                     ", ".join(se["dst_id"] for se in n["subnets"] if se.get("dst_id") and n["action"] != "skip")
                     or "-", verdict["action"]])
        if verdict.get("error"):
            issues.append(Issue("ERROR", verdict["error"], network=label(n["src"]["name"], n["src"]["id"])))
    out()
    out("ROLLBACK PLAN")
    display.table(("NETWORK", "VLAN", "DST NETWORK", "DST SUBNETS", "ACTION"), rows)
    display.print_issues(issues, with_port=False)
    if issues:  # refused before deleting anything: journal status unchanged (review F3)
        raise PreflightFailed("rollback refused; nothing changed")
    if args.dry_run:
        out()
        out("DRY-RUN: nothing changed. Roll back with the same command and -y.")
        return 0

    lock = jmod.Lock(os.path.dirname(os.path.abspath(path)))
    lock.acquire()
    try:
        total = len(entries)
        for idx, n in enumerate(entries, 1):
            head = f"[{idx}/{total}] net={label(n['src']['name'], n['src']['id'])}"
            v = _rollback_verdict(dst_ops, n, j)
            if v["kind"] in ("skip", "nothing", "done"):
                out(f"{head}  {v['action']}")
                continue
            if v.get("error"):  # appeared between the check above and now
                _rb_stop(j, n, idx, total, v["error"], args, path, refused=True)
            out(head)
            try:
                for se in n["subnets"]:
                    if not se.get("dst_id"):
                        continue
                    try:
                        dst_ops.delete_subnet(se["dst_id"])
                        out(f"  R2 deleted subnet {se['dst_id']} ({se['cidr']})")
                    except exceptions.NotFoundException:
                        out(f"  R2 subnet {se['dst_id']} already gone")
                    se["rollback_deleted"] = True
                    j.save()
                n["rollback"]["step"] = "subnets_deleted"
                j.save()
                try:
                    dst_ops.delete_network(v["dst_id"])
                    out(f"  R3 deleted network {v['dst_id']}")
                except exceptions.NotFoundException:
                    out(f"  R3 network {v['dst_id']} already gone")
                n["rollback"]["step"] = "deleted"
                n.setdefault("history", []).append({"at": j.now(), "phase": "rollback", "step": "deleted",
                                                    "detail": v["dst_id"]})
                j.save()
            except exceptions.SDKException as exc:
                _rb_stop(j, n, idx, total, err_text(exc), args, path, refused=False)
        pending = quota_mod.restore(dst_ops, j)
        if pending:
            j.status = "rollback_incomplete"
            j.save()
            for message in pending:
                out(f"  WARN quota restore pending: {message}")
            raise RollbackIncomplete(f"resources deleted but quota restore incomplete; journal {path}")
        j.status = "rolled_back"
        j.save()
        out()
        out(f"ROLLED BACK: journal {path}")
        return 0
    finally:
        lock.release()


def _creating_window(n: dict) -> tuple[float, float] | None:
    """Time window in which this journal could have created the network (around its
    network_creating step), so a tagged network made by a LATER run is never taken for ours."""
    ats = [jmod.parse_iso(h.get("at")) for h in n.get("history") or [] if h.get("step") == "network_creating"]
    ats = [a for a in ats if a is not None]
    if not ats:
        return None
    return min(ats) - match_mod.ADOPT_SKEW_SECONDS, max(ats) + match_mod.ADOPT_SKEW_SECONDS


def _in_window(d, window) -> bool:
    created = jmod.parse_iso(d.created_at)
    return window is None or created is None or window[0] <= created <= window[1]


def _rollback_verdict(dst_ops, n: dict, j: jmod.Journal) -> dict:
    """R1: decide what to do with one journal network."""
    step = n["apply"]["step"]
    if j.status == "aborted":
        return {"kind": "nothing", "action": "nothing created (journal aborted)", "dst_id": None}
    if n["action"] == "skip" or step == "skipped":
        return {"kind": "skip", "action": "SKIP (pre-existing)", "dst_id": n["dst"]["id"]}
    if (n.get("rollback") or {}).get("step") == "deleted":
        return {"kind": "done", "action": "already deleted", "dst_id": n["dst"]["id"]}
    dst_id = n["dst"]["id"]
    tag = match_mod.marker(n["src"]["id"])
    net = dst_ops.get_network(dst_id) if dst_id else None
    if net is None and step in ("pending", "network_creating"):
        q = {"provider_network_type": n["src"]["type"],
             "provider_physical_network": (n.get("network_attrs") or {}).get("provider_physical_network")}
        if n["src"]["type"] == "vlan":
            q["provider_segmentation_id"] = n["src"]["vlan"]
        window = _creating_window(n)
        cands = [d for d in dst_ops.networks(**q) if _in_window(d, window)]
        tagged = [d for d in cands if tag in (d.tags or [])]
        net = tagged[0] if tagged else None
        if net is None and step == "network_creating":
            # created by the interrupted run but the set_tags after the POST never happened?
            untagged = [d for d in cands if d.name == n["src"]["name"] and not dst_ops.subnets_of(d.id)]
            if untagged:
                d = untagged[0]
                return {"kind": "refuse", "action": "REFUSE", "dst_id": d.id,
                        "error": f"untagged dest network {d.id} ({d.name}) may have been created by the interrupted "
                                 f"run; {match_mod.adopt_hint(n['src']['id'], d.id)}"}
    if net is None:
        if step == "pending":
            return {"kind": "nothing", "action": "nothing created", "dst_id": None}
        return {"kind": "done", "action": "already deleted", "dst_id": dst_id}
    if tag not in (net.tags or []):
        return {"kind": "refuse", "action": "REFUSE", "dst_id": net.id,
                "error": f"dest network {net.id} has no tag {tag}: not created by this tool"}
    ports = dst_ops.ports_of(net.id)
    busy = [p for p in ports if p.device_owner not in ROLLBACK_ALLOWED_OWNERS]
    if busy:
        owners = ", ".join(sorted({p.device_owner or "-" for p in busy}))
        return {"kind": "refuse", "action": "REFUSE", "dst_id": net.id,
                "error": f"network in use: {len(busy)} ports ({owners})"}
    return {"kind": "delete", "action": f"delete {len(n['subnets'])} subnet(s) + network", "dst_id": net.id}


def _deleted_any(j) -> bool:
    return any((n.get("rollback") or {}).get("step") in ("subnets_deleted", "deleted")
               or any(se.get("rollback_deleted") for se in n["subnets"]) for n in j.data["networks"])


def _rb_stop(j, n, idx, total, reason, args, path, refused: bool):
    """Stop the rollback: journal becomes rollback_incomplete only after a partial delete;
    a refusal with nothing deleted leaves the journal status unchanged (exit 3)."""
    partial = _deleted_any(j)
    n["rollback"]["error"] = display.redact(reason)
    if partial:
        j.status = "rollback_incomplete"
    j.save()
    _rb_failed(j, n, idx, total, reason, args, path)
    if refused and not partial:
        raise PreflightFailed(f"rollback refused; nothing changed; journal {path}")
    raise RollbackIncomplete(f"rollback incomplete; journal {path}")


def _rb_failed(j, n, idx, total, reason, args, path) -> None:
    display.print_failed(
        f"FAILED at rollback network {idx}/{total}  network={display.name_and_id(n['src']['name'], n['src']['id'])}  "
        f"dest={n['dst']['id']}",
        [("step", n["rollback"].get("step") or "pending"), ("reason", reason), ("journal", path),
         ("continue", f"{_rollback_cmd(args, path)}     (same command; resumes automatically)")])

