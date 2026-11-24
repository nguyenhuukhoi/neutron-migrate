"""Small helpers shared by both subcommands."""

from __future__ import annotations

import re
import shlex
from contextlib import contextmanager
from typing import Iterable, Iterator, Sequence

from openstack import exceptions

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


@contextmanager
def admin_required(scope: str) -> Iterator[None]:
    """Any 403 outside the apply engine (agents, dhcp-agents of a network, ports, ...) means the
    credentials are not admin enough: preflight ERROR, exit 3, never a traceback (lab BUG-DM1).
    403s during apply are handled by the engines (FAILED block, exit 4/5)."""
    try:
        yield
    except exceptions.ForbiddenException as exc:
        raise PreflightFailed(f"admin credentials required on {scope}: {err_text(exc)}") from None


def err_text(exc: BaseException) -> str:
    """'<Class>: <message>' once; SDK HttpException messages already start with the class name
    (lab COSM-1: 'ConflictException: ConflictException: 409 ...')."""
    name = type(exc).__name__
    text = str(exc)
    if not text.startswith(f"{name}:"):
        text = f"{name}: {text}"
    return display.redact(text)
