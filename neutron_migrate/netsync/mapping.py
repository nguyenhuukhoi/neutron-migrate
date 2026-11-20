"""Source -> dest project mapping (DESIGN-NETSYNC §3)."""

from __future__ import annotations

import hashlib

import yaml
from openstack import exceptions

from neutron_migrate.display import Issue
from neutron_migrate.errors import UsageError
from neutron_migrate.neutron_ops import Project

DEFAULT_DOMAIN_IDS = ("default",)
DEFAULT_DOMAIN_NAMES = ("Default",)


def load_map(path: str | None) -> tuple[dict[str, str], str | None]:
    """Read ``--project-map`` (YAML ``src: dst``). Returns (mapping, sha256 of the file)."""
    if not path:
        return {}, None
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise UsageError(f"cannot read --project-map {path}: {exc}") from None
    try:
        data = yaml.safe_load(raw) or {}
    except yaml.YAMLError as exc:
        raise UsageError(f"--project-map {path} is not valid YAML: {exc}") from None
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise UsageError(f"--project-map {path} must be a mapping of 'source project: dest project' strings")
    return dict(data), hashlib.sha256(raw).hexdigest()


def _find(ops, token: str, domain_id: str | None = None) -> tuple[Project | None, str | None]:
    try:
        return ops.find_project(token, domain_id=domain_id), None
    except exceptions.DuplicateResource:
        return None, "ambiguous"
    except exceptions.ForbiddenException:
        return None, "identity API forbidden (403)"


def resolve(src_ops, dst_ops, src_project_ids: list[str], mapping: dict[str, str],
            issues: list[Issue]) -> dict[str, Project]:
    """Return {src project id: dest Project}; problems are appended to ``issues`` as ERROR."""
    result: dict[str, Project] = {}
    for key, value in mapping.items():
        sp, err = _find(src_ops, key)
        if sp is None:
            issues.append(Issue("ERROR", f"--project-map key '{key}': {err or 'not found'} in source"))
            continue
        dp, err = _find(dst_ops, value)
        if dp is None:
            issues.append(Issue("ERROR", f"--project-map value '{value}': {err or 'not found'} in dest"))
            continue
        result[sp.id] = dp

    for pid in sorted(set(src_project_ids)):
        if pid in result:
            continue
        sp, err = _find(src_ops, pid)
        if sp is None:
            issues.append(Issue("ERROR", f"source project {pid}: {err or 'not found'}"))
            continue
        domain_filter = None
        if sp.domain_id and sp.domain_id not in DEFAULT_DOMAIN_IDS:
            dname = src_ops.get_domain_name(sp.domain_id)
            if dname and dname not in DEFAULT_DOMAIN_NAMES:
                dd = dst_ops.find_domain(dname)
                if dd is None:
                    issues.append(Issue("ERROR", f"project '{sp.name}' ({pid}): domain '{dname}' not found in dest; "
                                                 "add to --project-map"))
                    continue
                domain_filter = dd[0]
        dp, err = _find(dst_ops, sp.name, domain_filter)
        if dp is None:
            if err == "ambiguous":
                issues.append(Issue("ERROR", f"project '{sp.name}' ({pid}) is ambiguous in dest (several domains); "
                                             "add to --project-map"))
            elif err:
                issues.append(Issue("ERROR", f"project '{sp.name}' ({pid}): {err} in dest"))
            else:
                issues.append(Issue("ERROR", f"project '{sp.name}' ({pid}) not found in dest; add to --project-map"))
            continue
        result[pid] = dp
    return result
