"""Console output shared by both subcommands (DESIGN-V2 §9).

Rules: everything goes to stdout with flush=True (one stream, ordered even when
piped); tables never truncate a cell (full UUIDs); the last column has free width;
secrets registered by the rc loader are scrubbed from any error text.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Iterable, Sequence

_SECRETS: set[str] = set()


def register_secret(value: str | None) -> None:
    """Remember a secret (password, token, app-credential secret) for redact()."""
    if value:
        _SECRETS.add(value)


def clear_secrets() -> None:
    _SECRETS.clear()


def redact(text: object) -> str:
    """Replace every registered secret in ``text`` with ``***``."""
    s = str(text)
    for secret in sorted(_SECRETS, key=len, reverse=True):
        s = s.replace(secret, "***")
    return s


def out(line: str = "") -> None:
    """Print one line to stdout and flush (sys.stdout looked up at call time)."""
    print(line, file=sys.stdout, flush=True)


def format_table(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> list[str]:
    rows = [[("" if v is None else str(v)) for v in r] for r in rows]
    headers = [str(h) for h in headers]
    widths = [len(h) for h in headers]
    for r in rows:
        for i, v in enumerate(r):
            if i < len(widths):
                widths[i] = max(widths[i], len(v))

    def fmt(cells: Sequence[str]) -> str:
        parts = [cells[i].ljust(widths[i]) for i in range(len(cells) - 1)]
        parts.append(cells[-1])
        return "  ".join(parts).rstrip()

    lines = [fmt(headers), "  ".join("-" * w for w in widths)]
    lines.extend(fmt(r) for r in rows)
    return lines


def table(headers: Sequence[str], rows: Iterable[Sequence[object]]) -> None:
    for line in format_table(headers, rows):
        out(line)


@dataclass
class Issue:
    """A preflight finding. ``port`` is unused by net-sync."""

    level: str  # ERROR | WARN | INFO
    reason: str
    network: str = "-"
    subnet: str = "-"
    port: str = "-"

    @property
    def is_error(self) -> bool:
        return self.level == "ERROR"


def print_issues(issues: Sequence[Issue], with_port: bool = True) -> None:
    if not issues:
        return
    order = {"ERROR": 0, "WARN": 1, "INFO": 2}
    ordered = sorted(issues, key=lambda i: order.get(i.level, 9))
    if with_port:
        headers = ("LEVEL", "NETWORK", "SUBNET", "PORT", "REASON")
        rows = [(i.level, i.network, i.subnet, i.port, redact(i.reason)) for i in ordered]
    else:
        headers = ("LEVEL", "NETWORK", "SUBNET", "REASON")
        rows = [(i.level, i.network, i.subnet, redact(i.reason)) for i in ordered]
    out()
    out("PREFLIGHT")
    table(headers, rows)


def print_failed(title: str, fields: Sequence[tuple[str, str]]) -> None:
    """Multi-line FAILED block (DESIGN-V2 §9.4)."""
    out()
    out(redact(title))
    width = max((len(k) for k, _ in fields), default=0)
    for key, value in fields:
        first, *rest = redact(value).split("\n")
        out(f"  {key.ljust(width)} : {first}")
        for line in rest:
            out(f"  {' ' * width}   {line}")


def ips_text(ips: Iterable[str]) -> str:
    """IP list as '10.0.0.2, 10.0.0.3' (never a raw list-of-dict)."""
    ips = list(ips)
    return ", ".join(ips) if ips else "-"


def label(name: str | None, uuid: str | None) -> str:
    """Name if set, otherwise the full UUID."""
    return name or uuid or "-"


def name_and_id(name: str | None, uuid: str | None) -> str:
    if name and uuid and name != uuid:
        return f"{name} ({uuid})"
    return uuid or name or "-"
