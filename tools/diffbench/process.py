"""Run one decoder as a bounded child process and measure its resources."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import time

STDERR_TAIL_BYTES = 4096
_KILL_GRACE_SECONDS = 2.0


def _peak_rss_bytes(ru_maxrss: int) -> int:
    # getrusage reports bytes on macOS and KiB on Linux.
    return ru_maxrss if sys.platform == "darwin" else ru_maxrss * 1024


def _tail(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - STDERR_TAIL_BYTES))
            return stream.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _kill_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def run_bounded(argv: list[str], *, stdout_path: Path, stderr_path: Path, timeout_seconds: float,
                cwd: Path, env: dict[str, str]) -> dict:
    """Run ``argv`` in its own process group with no stdin and a wall-clock limit.

    stdout/stderr go to files, so a chatty child cannot block on a full pipe
    or grow this process's memory. On timeout the whole group gets SIGTERM,
    then SIGKILL; the child is always reaped. CPU time and peak RSS come from
    wait4() for exactly this child.
    """
    if timeout_seconds <= 0:
        raise ValueError("Timeout must be positive")
    started = time.monotonic()
    with stdout_path.open("wb") as out, stderr_path.open("wb") as err:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, cwd=cwd,
                                env=env, start_new_session=True)
    timed_out = False
    status = usage = None
    try:
        delay = 0.002
        deadline = started + timeout_seconds
        while True:
            pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
            if pid:
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_group(proc.pid, signal.SIGTERM)
                grace = time.monotonic() + _KILL_GRACE_SECONDS
                while time.monotonic() < grace:
                    pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
                    if pid:
                        break
                    time.sleep(0.01)
                if not pid:
                    _kill_group(proc.pid, signal.SIGKILL)
                    _, status, usage = os.wait4(proc.pid, 0)
                break
            time.sleep(delay)
            delay = min(delay * 2, 0.05)
    except BaseException:
        _kill_group(proc.pid, signal.SIGKILL)
        os.wait4(proc.pid, 0)
        proc.returncode = -signal.SIGKILL
        raise
    finally:
        # Reap any grandchildren left in the group (a decoder must not outlive the run).
        _kill_group(proc.pid, signal.SIGKILL)
    wall = time.monotonic() - started
    proc.returncode = os.waitstatus_to_exitcode(status)
    exit_code = proc.returncode if proc.returncode >= 0 else None
    return {
        "argv": argv,
        "exit_code": exit_code,
        "terminated_by_signal": -proc.returncode if proc.returncode < 0 else None,
        "timed_out": timed_out,
        "timeout_seconds": timeout_seconds,
        "wall_seconds": wall,
        "cpu_user_seconds": usage.ru_utime,
        "cpu_system_seconds": usage.ru_stime,
        "cpu_seconds": usage.ru_utime + usage.ru_stime,
        "peak_rss_bytes": _peak_rss_bytes(usage.ru_maxrss),
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "stderr_tail": _tail(stderr_path),
        "ok": exit_code == 0 and not timed_out,
    }
