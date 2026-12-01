# Copyright (c) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0

import os
import signal

import psutil

from utils.logger import get_logger
logger = get_logger(__name__)
from utils.self_ident import is_own_process

# Never signal init / very low PIDs.
_MIN_KILLABLE_PID = 2


def _resolve_process(pid):
    """Validate the pid and return (name, cmdline, exe) hints, or (err, None, None).

    Returns a tuple where a non-None second element means success; when the pid is
    invalid or protected the first element is the human-readable refusal message.
    """
    if not isinstance(pid, int) or pid < _MIN_KILLABLE_PID:
        return f"Refusing to signal pid {pid}", None, None

    name, cmdline, exe = str(pid), "", ""
    try:
        proc = psutil.Process(pid)
        name = proc.name()
        cmdline = " ".join(proc.cmdline())
        exe = proc.exe()
    except psutil.NoSuchProcess:
        return f"Process {pid} no longer exists", None, None
    except psutil.AccessDenied:
        pass

    if is_own_process(pid, cmdline, exe):
        return f"Refusing to signal the SmartTune service itself (pid {pid})", None, None

    return name, cmdline, exe


def proc_start_time(pid):
    """Start time of ``pid`` in clock ticks since boot, or None if it is gone.

    Together with the pid this identifies one process for good: a recycled pid
    gets a different start time.  Used to make sure a signal sent to a pid we
    remembered (a held app) still reaches the process we meant.
    """
    try:
        with open(f"/proc/{int(pid)}/stat") as f:
            stat = f.read()
        # comm may contain spaces/parentheses; the fields after it start past the last ")".
        # starttime is field 22 overall, i.e. index 19 once pid and comm are cut off.
        return int(stat.rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError, TypeError):
        return None


def is_same_process(pid, start_time):
    """True if ``pid`` is alive and is the process that had ``start_time``.

    A missing ``start_time`` cannot vouch for anything, so it never matches.
    """
    return start_time is not None and proc_start_time(pid) == start_time


def kill_process(pid, force=False):
    """Send SIGTERM (or SIGKILL when force) to a PID. Returns (ok, message)."""
    name, cmdline, _ = _resolve_process(pid)
    if cmdline is None:
        return False, name  # name holds the refusal message

    try:
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
    except ProcessLookupError:
        return False, f"Process {pid} no longer exists"
    except PermissionError:
        return False, f"Permission denied to signal process {pid}"

    action = "Killed" if force else "Terminated"
    logger.info(f"{action} process {name} (pid={pid})")
    return True, f"{action} {name} (pid={pid})"


def suspend_process(pid, resume=False):
    """Freeze (SIGSTOP) or resume (SIGCONT) a PID. Returns (ok, message)."""
    name, cmdline, _ = _resolve_process(pid)
    if cmdline is None:
        return False, name  # name holds the refusal message

    try:
        os.kill(pid, signal.SIGCONT if resume else signal.SIGSTOP)
    except ProcessLookupError:
        return False, f"Process {pid} no longer exists"
    except PermissionError:
        return False, f"Permission denied to signal process {pid}"

    action = "Resumed" if resume else "Suspended"
    logger.info(f"{action} process {name} (pid={pid})")
    return True, f"{action} {name} (pid={pid})"
