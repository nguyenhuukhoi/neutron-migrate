"""Credentials from an OpenStack rc file or OS_* environment (DESIGN-V2 §12).

The rc file is sourced by ``bash`` in a scrubbed environment with stdin closed, and
only ``OS_*`` variables are kept. Nothing here ever prints a password, token or
application-credential secret; they are registered with display.redact().
"""

from __future__ import annotations

import getpass as _getpass
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Callable, Mapping

from neutron_migrate import display
from neutron_migrate.errors import UsageError

MAX_RC_SIZE = 64 * 1024
SOURCE_TIMEOUT = 15
SECRET_KEYS = ("OS_PASSWORD", "OS_TOKEN", "OS_APPLICATION_CREDENTIAL_SECRET")
_READ_RE = re.compile(r"^\s*read\b", re.MULTILINE)


@dataclass
class RcCreds:
    """OS_* variables of one cloud. ``source`` is the rc path or 'environment'."""

    values: dict[str, str]
    source: str
    prompts: bool = False
    _secret_keys: tuple[str, ...] = field(default=SECRET_KEYS, repr=False)

    def get(self, key: str, default: str | None = None) -> str | None:
        v = self.values.get(key)
        return v if v not in (None, "") else default

    @property
    def auth_url(self) -> str:
        return self.get("OS_AUTH_URL", "") or ""

    @property
    def username(self) -> str | None:
        return self.get("OS_USERNAME")

    @property
    def project(self) -> str | None:
        return self.get("OS_PROJECT_NAME") or self.get("OS_PROJECT_ID")

    @property
    def region(self) -> str | None:
        return self.get("OS_REGION_NAME")

    def public_info(self) -> dict:
        """What may appear in journals/logs: never a secret."""
        return {
            "auth_url": self.auth_url,
            "username": self.username,
            "project_name": self.project,
            "region": self.region,
        }

    def secrets(self) -> list[str]:
        return [self.values[k] for k in self._secret_keys if self.values.get(k)]

    def __repr__(self) -> str:  # never show secrets
        shown = {k: ("***" if k in self._secret_keys and v else v) for k, v in sorted(self.values.items())}
        return f"RcCreds(source={self.source!r}, values={shown!r})"

    __str__ = __repr__


def normalize_auth_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if u.lower().endswith("/v3"):
        u = u[:-3].rstrip("/")
    return u.lower()


def _auth_kind(values: Mapping[str, str]) -> str:
    declared = (values.get("OS_AUTH_TYPE") or values.get("OS_AUTH_PLUGIN") or "").strip().lower()
    if declared:
        if "applicationcredential" in declared:
            return "v3applicationcredential"
        if "token" in declared:
            return "v3token"
        return "password"
    if values.get("OS_APPLICATION_CREDENTIAL_SECRET"):
        return "v3applicationcredential"
    if values.get("OS_TOKEN") and not values.get("OS_PASSWORD"):
        return "v3token"
    return "password"


def _missing(values: Mapping[str, str]) -> list[str]:
    def has(*keys: str) -> bool:
        return any(values.get(k) for k in keys)

    req: list[tuple[str, ...]] = [("OS_AUTH_URL",)]
    kind = _auth_kind(values)
    if kind == "v3applicationcredential":
        req += [("OS_APPLICATION_CREDENTIAL_SECRET",)]
        if not values.get("OS_APPLICATION_CREDENTIAL_ID"):
            req += [("OS_APPLICATION_CREDENTIAL_NAME",), ("OS_USERNAME",),
                    ("OS_USER_DOMAIN_NAME", "OS_USER_DOMAIN_ID")]
    elif kind == "v3token":
        req += [("OS_TOKEN",), ("OS_PROJECT_NAME", "OS_PROJECT_ID"),
                ("OS_PROJECT_DOMAIN_NAME", "OS_PROJECT_DOMAIN_ID")]
    else:
        req += [("OS_USERNAME",), ("OS_PASSWORD",), ("OS_PROJECT_NAME", "OS_PROJECT_ID"),
                ("OS_USER_DOMAIN_NAME", "OS_USER_DOMAIN_ID"),
                ("OS_PROJECT_DOMAIN_NAME", "OS_PROJECT_DOMAIN_ID")]
    return ["|".join(keys) for keys in req if not has(*keys)]


def _validate(creds: RcCreds) -> RcCreds:
    missing = _missing(creds.values)
    if missing:
        raise UsageError(f"{creds.source}: missing required variable(s): {', '.join(missing)}")
    for s in creds.secrets():
        display.register_secret(s)
    return creds


def _filter_os(env: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if k.startswith("OS_")}


def creds_from_env(environ: Mapping[str, str] | None = None) -> RcCreds:
    """No --src-rc: take OS_* from the process environment (same filter/required set)."""
    env = os.environ if environ is None else environ
    return _validate(RcCreds(values=_filter_os(env), source="environment"))


def load_rc(
    path: str,
    *,
    environ: Mapping[str, str] | None = None,
    isatty: Callable[[], bool] | None = None,
    getpass: Callable[[str], str] | None = None,
    bash: str | None = None,
) -> RcCreds:
    """Source ``path`` with bash and return its OS_* variables."""
    env = os.environ if environ is None else environ
    isatty = isatty or (lambda: bool(sys.stdin and sys.stdin.isatty()))
    getpass = getpass or _getpass.getpass

    if not os.path.exists(path):
        raise UsageError(f"rc file not found: {path}")
    if os.path.isdir(path):
        raise UsageError(f"rc file is a directory: {path}")
    if os.path.getsize(path) > MAX_RC_SIZE:
        raise UsageError(f"rc file larger than {MAX_RC_SIZE} bytes: {path}")
    with open(path, encoding="utf-8", errors="replace") as fh:
        prompts = bool(_READ_RE.search(fh.read()))

    bash = bash or shutil.which("bash")
    if not bash:
        raise UsageError("bash is required to read rc files (run on the Linux deployment node)")

    child_env = {k: env[k] for k in ("PATH", "HOME", "LANG") if env.get(k)}
    if env.get("OS_PASSWORD"):
        child_env["OS_PASSWORD"] = env["OS_PASSWORD"]
    try:
        proc = subprocess.run(
            [bash, "-c", 'set -a; source "$1"; env -0', "_", path],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=SOURCE_TIMEOUT,
            env=child_env,
        )
    except subprocess.TimeoutExpired:
        raise UsageError(f"timed out after {SOURCE_TIMEOUT}s sourcing rc file {path}") from None
    except OSError as exc:
        raise UsageError(f"cannot run bash to source {path}: {exc}") from None

    values: dict[str, str] = {}
    for chunk in proc.stdout.split(b"\0"):
        if not chunk or b"=" not in chunk:
            continue
        key, _, val = chunk.partition(b"=")
        k = key.decode("utf-8", "replace").strip()
        if k.startswith("OS_"):
            values[k] = val.decode("utf-8", "replace")
    for key in SECRET_KEYS:  # known before any message is built, so stderr can be scrubbed
        display.register_secret(values.get(key))
    display.register_secret(env.get("OS_PASSWORD"))
    stderr = display.redact(proc.stderr.decode("utf-8", "replace").strip()) or "(no stderr)"
    if proc.returncode != 0:
        raise UsageError(f"bash exited {proc.returncode} while sourcing rc file {path}: {stderr}")
    if not values:
        raise UsageError(f"rc file {path} exported no OS_* variables; bash stderr: {stderr}")

    if not values.get("OS_PASSWORD") and env.get("OS_PASSWORD"):
        values["OS_PASSWORD"] = env["OS_PASSWORD"]
    creds = RcCreds(values=values, source=path, prompts=prompts)
    if not values.get("OS_PASSWORD") and prompts and _auth_kind(values) == "password":
        if not isatty():
            raise UsageError(f"rc file {path} prompts for password; export OS_PASSWORD")
        try:
            pw = getpass(f"OS_PASSWORD for {path}: ")
        except (EOFError, OSError):  # terminal closed / stdin at EOF (lab BUG-DM3)
            raise UsageError(f"rc file {path} prompts for password but none could be read from the terminal "
                             "(EOF); export OS_PASSWORD") from None
        except KeyboardInterrupt:
            raise UsageError(f"password prompt for {path} interrupted; export OS_PASSWORD") from None
        if not pw:
            raise UsageError(f"rc file {path} prompts for password and an empty password was entered; "
                             "export OS_PASSWORD")
        values["OS_PASSWORD"] = pw
    return _validate(creds)


def connect_kwargs(creds: RcCreds) -> dict:
    """Explicit keyword arguments for openstack.connect(): no clouds.yaml, no env."""
    v = creds.values
    kind = _auth_kind(v)
    auth: dict[str, str] = {"auth_url": v["OS_AUTH_URL"]}
    mapping = {
        "OS_USERNAME": "username",
        "OS_PASSWORD": "password",
        "OS_PROJECT_NAME": "project_name",
        "OS_PROJECT_ID": "project_id",
        "OS_USER_DOMAIN_NAME": "user_domain_name",
        "OS_USER_DOMAIN_ID": "user_domain_id",
        "OS_PROJECT_DOMAIN_NAME": "project_domain_name",
        "OS_PROJECT_DOMAIN_ID": "project_domain_id",
    }
    if kind == "v3applicationcredential":
        mapping = {
            "OS_APPLICATION_CREDENTIAL_ID": "application_credential_id",
            "OS_APPLICATION_CREDENTIAL_NAME": "application_credential_name",
            "OS_APPLICATION_CREDENTIAL_SECRET": "application_credential_secret",
            "OS_USERNAME": "username",
            "OS_USER_DOMAIN_NAME": "user_domain_name",
            "OS_USER_DOMAIN_ID": "user_domain_id",
        }
    elif kind == "v3token":
        mapping = {
            "OS_TOKEN": "token",
            "OS_PROJECT_NAME": "project_name",
            "OS_PROJECT_ID": "project_id",
            "OS_PROJECT_DOMAIN_NAME": "project_domain_name",
            "OS_PROJECT_DOMAIN_ID": "project_domain_id",
        }
    for env_key, auth_key in mapping.items():
        if v.get(env_key):
            auth[auth_key] = v[env_key]

    kwargs: dict = {
        "load_yaml_config": False,
        "load_envvars": False,
        "auth_type": kind,
        "auth": auth,
    }
    if v.get("OS_REGION_NAME"):
        kwargs["region_name"] = v["OS_REGION_NAME"]
    interface = v.get("OS_INTERFACE") or v.get("OS_ENDPOINT_TYPE")
    if interface:
        interface = interface.strip()
        if interface.lower().endswith("url"):
            interface = interface[:-3]
        kwargs["interface"] = interface.lower()
    if v.get("OS_CACERT"):
        kwargs["cacert"] = v["OS_CACERT"]
    insecure = (v.get("OS_INSECURE") or "").strip().lower() in ("1", "true", "yes", "on")
    kwargs["verify"] = not insecure
    return kwargs


def connect(creds: RcCreds, connect_fn: Callable | None = None):
    """Return an openstack Connection built only from ``creds``."""
    if connect_fn is None:
        import openstack

        connect_fn = openstack.connect
    return connect_fn(**connect_kwargs(creds))
