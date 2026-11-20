"""Source network selection (DESIGN-V2 §6 F2-F3; reused by net-sync P3).

* --project NAME|ID: identity.find_project; on 403 a UUID-looking token is used as a
  project ID (M1), a name cannot be resolved without identity access -> ERROR.
* project names for display come from identity.projects() inside try/except (M1).
* --network NAME|ID is resolved *after* the project filter (M3).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from openstack import exceptions

from neutron_migrate.common import looks_like_uuid
from neutron_migrate.display import Issue
from neutron_migrate.neutron_ops import Network


@dataclass
class Selection:
    project_ids: list[str] = field(default_factory=list)
    networks: list[Network] = field(default_factory=list)
    project_names: dict[str, str] = field(default_factory=dict)
    issues: list[Issue] = field(default_factory=list)

    @property
    def network_ids(self) -> list[str]:
        return sorted(n.id for n in self.networks)

    def project_name(self, project_id: str | None) -> str:
        if not project_id:
            return "-"
        return self.project_names.get(project_id) or project_id


def _resolve_project(ops, token: str, sel: Selection) -> str | None:
    try:
        p = ops.find_project(token)
    except exceptions.DuplicateResource:
        sel.issues.append(Issue("ERROR", f"project '{token}' is ambiguous; use the project ID"))
        return None
    except exceptions.ForbiddenException:
        if looks_like_uuid(token):
            try:
                ops.networks(project_id=token)
            except exceptions.SDKException as exc:
                sel.issues.append(Issue("ERROR", f"project '{token}': cannot list its networks: {exc}"))
                return None
            sel.issues.append(Issue("WARN", f"identity API forbidden (403); using '{token}' as project ID"))
            return token
        sel.issues.append(Issue(
            "ERROR", f"cannot resolve project name '{token}': identity API forbidden (403); pass the project ID"))
        return None
    if p is None:
        sel.issues.append(Issue("ERROR", f"project '{token}' not found"))
        return None
    sel.project_names[p.id] = p.name
    return p.id


def resolve(ops, project_tokens: list[str] | None, network_tokens: list[str] | None) -> Selection:
    sel = Selection()
    for token in project_tokens or []:
        pid = _resolve_project(ops, token, sel)
        if pid and pid not in sel.project_ids:
            sel.project_ids.append(pid)
    if any(i.is_error for i in sel.issues):
        return sel

    try:
        for p in ops.projects():
            sel.project_names.setdefault(p.id, p.name)
    except Exception:  # noqa: BLE001 - display only (M1)
        pass

    chosen: dict[str, Network] = {}
    if project_tokens:
        candidates: list[Network] = []
        for pid in sel.project_ids:
            candidates.extend(ops.networks(project_id=pid))
        if network_tokens:
            for token in network_tokens:
                matches = [n for n in candidates if n.id == token or n.name == token]
                uniq = {n.id: n for n in matches}
                if not uniq:
                    sel.issues.append(Issue("ERROR", f"network '{token}' not found in the selected project(s)",
                                            network=token))
                elif len(uniq) > 1:
                    sel.issues.append(Issue(
                        "ERROR", f"network name '{token}' is ambiguous: {', '.join(sorted(uniq))}", network=token))
                else:
                    n = next(iter(uniq.values()))
                    chosen[n.id] = n
        else:
            for n in candidates:
                chosen[n.id] = n
    else:
        for token in network_tokens or []:
            found = None
            if looks_like_uuid(token):
                found = ops.get_network(token)
            if found is None:
                matches = ops.networks(name=token)
                if not matches:
                    sel.issues.append(Issue("ERROR", f"network '{token}' not found", network=token))
                    continue
                if len(matches) > 1:
                    sel.issues.append(Issue(
                        "ERROR", f"network name '{token}' is ambiguous: {', '.join(sorted(m.id for m in matches))}",
                        network=token))
                    continue
                found = matches[0]
            chosen[found.id] = found
    sel.networks = sorted(chosen.values(), key=lambda n: (n.name, n.id))
    if not sel.networks and not any(i.is_error for i in sel.issues):
        sel.issues.append(Issue("ERROR", "selection matches no network"))
    return sel
