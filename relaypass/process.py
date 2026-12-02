"""Cross-platform (Windows + POSIX) process runner, PID liveness, and atomic lockfile."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .core import RelayError


def pid_alive(pid: int) -> bool:
    """Check whether a process ID is currently alive on Windows or POSIX."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            # ERROR_ACCESS_DENIED (5) means process exists under another privilege level
            return err == 5
        try:
            code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_tree(proc: subprocess.Popen) -> None:
    """Conservatively terminate a child process and its process tree on Windows or POSIX."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            with contextlib.suppress(OSError):
                proc.kill()
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)


@dataclass
class RunOutput:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False


def run_cli(
    argv: list[str],
    *,
    cwd: Path,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
) -> RunOutput:
    """Execute a CLI command with stdin piping, UTF-8 capture, timeout, and tree cleanup."""
    kwargs: dict = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True

    t0 = time.perf_counter()
    try:
        proc = subprocess.Popen(argv, **kwargs)
    except OSError as exc:
        raise RelayError("process_spawn_failed", f"Failed to launch {argv[0]}: {exc}") from exc

    timed_out = False
    payload = stdin_text.encode("utf-8") if stdin_text is not None else b""
    try:
        out_b, err_b = proc.communicate(input=payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        terminate_tree(proc)
        try:
            out_b, err_b = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            out_b, err_b = b"", b""

    duration_ms = int(round((time.perf_counter() - t0) * 1000))
    out_s = (out_b or b"").decode("utf-8", errors="replace")
    err_s = (err_b or b"").decode("utf-8", errors="replace")

    if stdout_path is not None:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        stdout_path.write_text(out_s, encoding="utf-8", newline="\n")
    if stderr_path is not None:
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.write_text(err_s, encoding="utf-8", newline="\n")

    return RunOutput(
        exit_code=proc.returncode if proc.returncode is not None else -1,
        stdout=out_s,
        stderr=err_s,
        duration_ms=duration_ms,
        timed_out=timed_out,
    )


@contextlib.contextmanager
def file_lock(lock_path: Path, *, timeout: float = 15.0, stale_after: float = 300.0) -> Iterator[None]:
    """Cross-platform atomic lockfile using O_CREAT | O_EXCL with stale-PID recovery (zero fcntl)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            meta = json.dumps({"pid": os.getpid(), "created": time.time()}).encode("utf-8")
            os.write(fd, meta)
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            if _try_evict_stale(lock_path, stale_after):
                continue
            if time.monotonic() >= deadline:
                raise RelayError("lock_timeout", f"Timed out waiting for lock {lock_path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            lock_path.unlink()


def _try_evict_stale(lock_path: Path, stale_after: float) -> bool:
    try:
        raw = lock_path.read_text(encoding="utf-8")
        info = json.loads(raw)
        pid = info.get("pid")
        created = float(info.get("created", 0))
    except (OSError, ValueError, TypeError):
        # Partially written or unreadable: only evict if older than 5 seconds.
        try:
            if time.time() - lock_path.stat().st_mtime > 5.0:
                lock_path.unlink(missing_ok=True)
                return True
        except OSError:
            return True
        return False

    if (isinstance(pid, int) and not pid_alive(pid)) or (time.time() - created > stale_after):
        with contextlib.suppress(OSError):
            lock_path.unlink(missing_ok=True)
        return True
    return False
