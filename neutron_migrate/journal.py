"""Journal (schema 2 only) + directory lock, shared by dhcp-move and net-sync.

* write: tmp file created with O_EXCL and mode 0600, fsync, os.replace (no window
  where the file has umask permissions);
* never contains secrets (callers only store auth_url/username/project);
* ``schema != 2`` is rejected with exit 2 (old v1 journals are not supported).
"""

from __future__ import annotations

import errno
import json
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Iterable

from neutron_migrate import __version__
from neutron_migrate.errors import UsageError

SCHEMA = 2
REQUIRED_TOP = ("schema", "tool", "transaction_id", "created_at", "status", "selection")
REQUIRED_BY_TOOL = {
    "dhcp-move": ("ports", ("network_id", "port_id", "agent", "before", "after", "apply", "rollback")),
    "net-sync": ("networks", ("src", "dst", "action", "subnets", "apply", "rollback")),
}
INCOMPLETE_APPLY = ("in_progress", "apply_incomplete")
INCOMPLETE_ANY = ("in_progress", "apply_incomplete", "rollback_incomplete")


def iso(ts: float | None = None) -> str:
    t = time.time() if ts is None else ts
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value: str | None) -> float | None:
    if not value:
        return None
    s = str(value).strip().replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def atomic_write_json(path: str, data: dict) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        payload = json.dumps(data, indent=1, sort_keys=False).encode("utf-8")
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


class Journal:
    def __init__(self, path: str, data: dict, clock=time.time):
        self.path = path
        self.data = data
        self._clock = clock

    # ------------------------------------------------------------------ create / load
    @classmethod
    def new(cls, directory: str, tool: str, body: dict, clock=time.time) -> "Journal":
        os.makedirs(directory, exist_ok=True)
        tx = str(uuid.uuid4())
        now = iso(clock())
        data = {
            "schema": SCHEMA,
            "tool": tool,
            "tool_version": __version__,
            "transaction_id": tx,
            "created_at": now,
            "updated_at": now,
        }
        data.update(body)
        j = cls(os.path.join(directory, f"{tool}-{tx}.json"), data, clock)
        j.save()
        return j

    @classmethod
    def load(cls, path: str, tool: str | None = None, clock=time.time) -> "Journal":
        if not os.path.isfile(path):
            raise UsageError(f"journal not found: {path}")
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            raise UsageError(f"cannot read journal {path}: {exc}") from None
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            schema = data.get("schema") if isinstance(data, dict) else None
            raise UsageError(f"unsupported journal schema {schema!r} in {path} (only schema {SCHEMA})")
        if tool and data.get("tool") != tool:
            raise UsageError(f"journal {path} belongs to tool {data.get('tool')!r}, not {tool!r}")
        validate(path, data)
        return cls(path, data, clock)

    # ------------------------------------------------------------------ helpers
    @property
    def status(self) -> str:
        return self.data.get("status", "")

    @status.setter
    def status(self, value: str) -> None:
        self.data["status"] = value

    def now(self) -> str:
        return iso(self._clock())

    def save(self) -> None:
        self.data["updated_at"] = iso(self._clock())
        atomic_write_json(self.path, self.data)


def validate(path: str, data: dict) -> None:
    """Required keys of a schema-2 journal; anything missing is exit 2 with the key names."""
    missing = [k for k in REQUIRED_TOP if k not in data]
    spec = REQUIRED_BY_TOOL.get(data.get("tool"))
    if spec is None:
        raise UsageError(f"journal {path}: unknown tool {data.get('tool')!r}")
    list_key, entry_keys = spec
    items = data.get(list_key)
    if not isinstance(items, list):
        missing.append(f"{list_key} (list)")
        items = []
    if not isinstance(data.get("selection", {}), dict):
        missing.append("selection (object)")
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            missing.append(f"{list_key}[{i}] (object)")
            continue
        missing += [f"{list_key}[{i}].{k}" for k in entry_keys if k not in item]
    if missing:
        raise UsageError(f"journal {path} is missing required key(s): {', '.join(missing)}")


def _selection_networks(selection: dict) -> set[str]:
    return set(selection.get("network_ids") or [])


def find_resumable(directory: str, tool: str, selection: dict,
                   identity_keys: Iterable[str]) -> tuple["Journal | None", list["Journal"]]:
    """Return (journal to resume, conflicting incomplete journals).

    Resume candidate (review decision 2A): status in_progress/apply_incomplete, the same
    values for every ``identity_keys`` entry (cloud identity, --exclude, ...) and every
    network of the journal inside the current selection. Networks selected now but not in
    the journal are left for the next run.
    Conflict: any other incomplete journal (incl. rollback_incomplete) that touches one
    of the selected networks.
    """
    identity_keys = tuple(identity_keys)
    resume = None
    conflicts: list[Journal] = []
    if not os.path.isdir(directory):
        return None, []
    wanted = _selection_networks(selection)
    for name in sorted(os.listdir(directory)):
        if not (name.startswith(f"{tool}-") and name.endswith(".json")):
            continue
        path = os.path.join(directory, name)
        try:
            j = Journal.load(path, tool)
        except UsageError:
            continue
        if j.status not in INCOMPLETE_ANY:
            continue
        sel = j.data.get("selection") or {}
        nets = _selection_networks(sel)
        same_identity = all(sel.get(k) == selection.get(k) for k in identity_keys)
        if same_identity and nets and nets <= wanted and j.status in INCOMPLETE_APPLY and resume is None:
            resume = j
        elif nets & wanted:
            conflicts.append(j)
    return resume, conflicts


class Lock:
    """``<dir>/.lock`` created with O_EXCL holding the PID.

    A lock left by a dead process (POSIX only: kill(pid, 0)) is taken over.
    """

    def __init__(self, directory: str):
        self.directory = directory
        self.path = os.path.join(directory, ".lock")
        self.held = False

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if os.name != "posix":
            return True  # cannot probe safely: os.kill on Windows terminates
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def acquire(self) -> None:
        os.makedirs(self.directory, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pid = self._read_pid()
                if pid and pid != os.getpid() and not self._pid_alive(pid):
                    try:
                        os.unlink(self.path)
                    except FileNotFoundError:
                        pass
                    continue
                raise UsageError(
                    f"another neutron-migrate run holds {self.path} (pid {pid}); "
                    "wait for it, or remove the file if that process is gone"
                ) from None
            with os.fdopen(fd, "w") as fh:
                fh.write(str(os.getpid()))
            self.held = True
            return
        raise UsageError(f"cannot acquire lock {self.path}")

    def _read_pid(self) -> int | None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                return int(fh.read().strip() or 0) or None
        except (OSError, ValueError):
            return None

    def release(self) -> None:
        if self.held:
            try:
                os.unlink(self.path)
            except OSError as exc:  # pragma: no cover
                if exc.errno != errno.ENOENT:
                    raise
            self.held = False

    def __enter__(self) -> "Lock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def resolve_journal_path(path: str, journal_dir: str) -> str:
    """--rollback JOURNAL: use it as given if it exists, else relative to --journal-dir."""
    if os.path.isfile(path) or os.path.isabs(path):
        return path
    candidate = os.path.join(journal_dir, path)
    if os.path.isfile(candidate):
        return candidate
    candidate = os.path.join(journal_dir, os.path.basename(path))
    if os.path.isfile(candidate):
        return candidate
    return path


def overlapping(journals: Iterable[Journal]) -> str:
    return ", ".join(f"{j.path} ({j.status})" for j in journals)
