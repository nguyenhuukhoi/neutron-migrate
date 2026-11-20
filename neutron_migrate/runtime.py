"""Injectable side effects (clock, sleep, subprocess, tty, cloud factory).

Production uses the defaults; unit tests pass a Runtime with fakes so no test ever
sleeps, prompts or opens a network connection.
"""

from __future__ import annotations

import getpass as _getpass
import os
import subprocess
import sys
import time as _time
from dataclasses import dataclass, field
from typing import Callable, Mapping


def _default_make_ops(creds):
    from neutron_migrate import rc
    from neutron_migrate.neutron_ops import NeutronOps

    return NeutronOps(rc.connect(creds))


def _default_load_rc(path, rt):
    from neutron_migrate import rc

    return rc.load_rc(path, environ=rt.environ, isatty=rt.isatty, getpass=rt.getpass, bash=rt.bash)


def _default_run_cmd(cmd: str, timeout: float) -> int:
    """Run a --verify-cmd; returns rc (124 on timeout, like coreutils timeout)."""
    try:
        proc = subprocess.run(cmd, shell=True, timeout=timeout)  # noqa: S602 - operator template
    except subprocess.TimeoutExpired:
        return 124
    return proc.returncode


@dataclass
class Runtime:
    time: Callable[[], float] = _time.time
    sleep: Callable[[float], None] = _time.sleep
    run_cmd: Callable[[str, float], int] = _default_run_cmd
    isatty: Callable[[], bool] = field(default=lambda: bool(sys.stdin and sys.stdin.isatty()))
    getpass: Callable[[str], str] = _getpass.getpass
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    make_ops: Callable = _default_make_ops
    load_rc: Callable = _default_load_rc
    bash: str | None = None
