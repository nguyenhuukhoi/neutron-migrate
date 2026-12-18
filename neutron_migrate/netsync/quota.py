"""Journaled destination quota increases and conservative restoration."""

from __future__ import annotations

from neutron_migrate import journal as jmod
from neutron_migrate.common import err_text
from neutron_migrate.display import out
from neutron_migrate.netsync.planner import quota_needs


class QuotaError(Exception):
    pass


def _details(ops, project_id: str) -> dict:
    try:
        return ops.quota_details(project_id)
    except Exception as exc:
        raise QuotaError(f"cannot read dest quota of project {project_id}: {err_text(exc)}") from None


def _numbers(details: dict, project_id: str, resource: str) -> tuple[int, int, int]:
    d = details.get(resource) or {}
    limit, used, reserved = d.get("limit"), d.get("used"), d.get("reserved", 0)
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in (limit, used, reserved)) or used < 0 or reserved < 0:
        raise QuotaError(f"invalid dest {resource} quota details for project {project_id}")
    return limit, used, reserved


def raise_needed(ops, journal: jmod.Journal) -> None:
    """Save old/target limits before PUT; a rerun reconciles a crash after the PUT."""
    changes = journal.data.setdefault("quota_changes", {})
    needs = quota_needs(journal.data["networks"])
    for pid in sorted(set(needs) | set(changes)):
        details = _details(ops, pid)
        rows = changes.setdefault(pid, {})
        update = {}
        for resource in ("network", "subnet", "port"):
            current, used, reserved = _numbers(details, pid, resource)
            wanted = used + reserved + needs.get(pid, {}).get(resource, 0)
            row = rows.get(resource)
            if row:
                before, target = row["before"], row["target"]
                if current not in (before, target):
                    raise QuotaError(f"dest {resource} quota of project {pid} changed outside this journal: "
                                     f"current {current}, expected {before} or {target}")
                if current == before:
                    # A previous failure restored it, or the process stopped before PUT.
                    target = max(target, wanted)
                    row["target"] = target
                    if target > before:
                        update[resource] = target
                elif current >= 0 and wanted > current:
                    row["target"] = wanted
                    update[resource] = wanted
                row["state"] = "planned" if resource in update else "raised"
            elif current >= 0 and wanted > current:
                rows[resource] = {"before": current, "target": wanted, "state": "planned"}
                update[resource] = wanted
        if not update:
            continue
        journal.save()
        try:
            ops.update_quota(pid, update)
        except Exception as exc:
            raise QuotaError(f"cannot raise dest quota of project {pid}: {err_text(exc)}") from None
        for resource, target in update.items():
            rows[resource]["state"] = "raised"
            out(f"  QUOTA project={pid} {resource}: {rows[resource]['before']} -> {target}")
        journal.save()


def restore(ops, journal: jmod.Journal) -> list[str]:
    """Restore only our limits and only when current usage fits the old limit.

    Return messages for limits left raised. A later rollback retries them after deletion.
    """
    pending = []
    for pid, rows in sorted(journal.data.get("quota_changes", {}).items()):
        try:
            details = _details(ops, pid)
        except QuotaError as exc:
            pending.append(str(exc))
            continue
        update = {}
        for resource, row in rows.items():
            try:
                current, used, reserved = _numbers(details, pid, resource)
            except QuotaError as exc:
                pending.append(str(exc))
                continue
            before, target = row["before"], row["target"]
            if current == before:
                row["state"] = "restored"
            elif current != target:
                pending.append(f"dest {resource} quota of project {pid} changed outside this journal: "
                               f"current {current}, expected {target}; refusing to overwrite")
            elif used + reserved > before:
                pending.append(f"dest {resource} quota of project {pid}: used {used} + reserved {reserved} exceeds "
                               f"old limit {before}; delete created resources, then rerun rollback")
            else:
                update[resource] = before
        if update:
            try:
                ops.update_quota(pid, update)
            except Exception as exc:
                pending.append(f"cannot restore dest quota of project {pid}: {err_text(exc)}")
            else:
                for resource, before in update.items():
                    rows[resource]["state"] = "restored"
                    out(f"  QUOTA restored project={pid} {resource}: {before}")
        journal.save()
    return pending
