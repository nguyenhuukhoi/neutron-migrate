"""Small helpers shared by both subcommands."""

from __future__ import annotations

import re
import shlex
from typing import Iterable, Sequence

from neutron_migrate import display, rc
from neutron_migrate.errors import PreflightFailed

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")


def looks_like_uuid(value: str) -> bool:
    return bool(_UUID_RE.match(value or ""))


def load_creds(path: str | None, rt) -> rc.RcCreds:
    """--src-rc/--dst-rc FILE, or OS_* from the environment when ``path`` is None."""
    if path:
        return rt.load_rc(path, rt)
    return rc.creds_from_env(rt.environ)


def check_auth(ops, label: str) -> None:
    """F0: one token request; failure is a preflight ERROR (exit 3)."""
    try:
        ops.check_auth()
    except Exception as exc:  # keystoneauth / SDK errors of any kind
        raise PreflightFailed(f"{label}: authentication failed: {display.redact(exc)}") from None


def fixed_key(fixed_ips: Iterable[dict] | None) -> list[tuple[str, str]]:
    return sorted((f.get("subnet_id") or "", f.get("ip_address") or "") for f in (fixed_ips or []))


def same_fixed(a, b) -> bool:
    return fixed_key(a) == fixed_key(b)


def command_line(prog: str, argv: Sequence[str]) -> str:
    return " ".join([prog] + [shlex.quote(a) for a in argv])


def err_text(exc: BaseException) -> str:
    return display.redact(f"{type(exc).__name__}: {exc}")
