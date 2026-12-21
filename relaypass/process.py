"""Cross-platform (Windows + POSIX) process runner, PID liveness, and atomic lockfile."""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from .core import RelayError


_active_cancel_file: contextvars.ContextVar[Path | None] = contextvars.ContextVar("active_cancel_file", default=None)


def active_cancel_file() -> Path | None:
    return _active_cancel_file.get()


@contextlib.contextmanager
def cancel_file_scope(path: Path | None) -> Iterator[None]:
    token = _active_cancel_file.set(path)
    try:
        yield
    finally:
        _active_cancel_file.reset(token)


def process_identity(pid: int) -> dict[str, Any] | None:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetProcessTimes.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        )
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel32.GetProcessTimes(handle, *(ctypes.byref(value) for value in (created, exited, kernel, user))):
                return None
            born = (created.dwHighDateTime << 32) | created.dwLowDateTime
            return {"pid": pid, "born": born}
        finally:
            kernel32.CloseHandle(handle)
    if sys.platform == "linux":
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            fields = stat.rpartition(")")[2].split()
            return {"pid": pid, "born": int(fields[19])}
        except (OSError, ValueError, IndexError):
            return None
    return {"pid": pid, "born": None}


def get_process_born(pid: int) -> int | float | None:
    identity = process_identity(pid)
    return identity.get("born") if identity is not None else None


def same_born(a: int | float | None, b: int | float | None) -> bool:
    if a is None or b is None:
        return a is b
    if isinstance(a, bool) or isinstance(b, bool):
        return False
    if isinstance(a, int) and isinstance(b, int):
        return a == b
    try:
        return abs(float(a) - float(b)) <= 0.001
    except (TypeError, ValueError, OverflowError):
        return False


def pid_alive(pid: int) -> bool:
    """Check whether a process ID is currently alive on Windows or POSIX."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        # Explicit signatures: default c_int would truncate 64-bit HANDLEs on x64.
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = getattr(ctypes, "get_last_error")()
            # ERROR_ACCESS_DENIED (5) means process exists under another privilege level
            return err == 5
        try:
            code = wintypes.DWORD(0)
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


class _WinJobObject:
    """Win32 Job Object (KILL_ON_JOB_CLOSE) so the whole spawned tree dies even if the shell exits first."""

    def __init__(self) -> None:
        self.handle = None
        self._k: Any = None
        if os.name != "nt":
            return
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                (name, ctypes.c_uint64)
                for name in (
                    "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                    "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
                )
            ]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC_LIMIT),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        k.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        k.TerminateJobObject.restype = wintypes.BOOL
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.OpenProcess.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        k.CloseHandle.restype = wintypes.BOOL
        handle = k.CreateJobObjectW(None, None)
        if not handle:
            return
        info = EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        # 9 == JobObjectExtendedLimitInformation
        if not k.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
            k.CloseHandle(handle)
            return
        self._k = k
        self.handle = handle

    def assign(self, pid: int) -> bool:
        if not self.handle:
            return False
        PROCESS_TERMINATE = 0x0001
        PROCESS_SET_QUOTA = 0x0100
        ph = self._k.OpenProcess(PROCESS_TERMINATE | PROCESS_SET_QUOTA, False, pid)
        if not ph:
            return False
        try:
            return bool(self._k.AssignProcessToJobObject(self.handle, ph))
        finally:
            self._k.CloseHandle(ph)

    def terminate(self) -> None:
        if self.handle:
            self._k.TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        if self.handle:
            self._k.CloseHandle(self.handle)
            self.handle = None


def terminate_tree(proc: subprocess.Popen) -> None:
    """Terminate a child process tree even when the direct child already exited (grandchildren may live on)."""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    proc.kill()
        return
    # The process group can still contain grandchildren after the leader exited:
    # signal the whole group regardless of proc.poll().
    with contextlib.suppress(OSError):
        getattr(os, "killpg")(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)
    with contextlib.suppress(OSError):
        getattr(os, "killpg")(proc.pid, getattr(signal, "SIGKILL"))


@dataclass
class RunOutput:
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    canceled: bool = False
    stopped_reason: str | None = None


def _terminate_spawned(proc: subprocess.Popen, job: _WinJobObject | None) -> None:
    if job is not None:
        job.terminate()
        if os.name == "nt":
            # Keep the Job handle open until taskkill has finished to prevent PID reuse.
            terminate_tree(proc)
    else:
        terminate_tree(proc)


def _drain_pipe(pipe: Any, chunks: list[bytes]) -> None:
    with pipe:
        while chunk := pipe.read(65536):
            chunks.append(chunk)


def _write_stdin(proc: subprocess.Popen, payload: bytes) -> None:
    stdin = proc.stdin
    if stdin is None:
        return
    try:
        stdin.write(payload)
        stdin.flush()
    except (BrokenPipeError, OSError):
        pass
    finally:
        with contextlib.suppress(OSError):
            stdin.close()


def _poll_communicate(
    proc: subprocess.Popen, payload: bytes | None, marker: Path, deadline: float | None, job: _WinJobObject | None
) -> tuple[bytes, bytes, bool, bool]:
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    threads = [
        threading.Thread(target=_drain_pipe, args=(proc.stdout, out_chunks), daemon=True),
        threading.Thread(target=_drain_pipe, args=(proc.stderr, err_chunks), daemon=True),
    ]
    if payload is not None:
        threads.append(threading.Thread(target=_write_stdin, args=(proc, payload), daemon=True))
    for thread in threads:
        thread.start()
    timed_out = canceled = False
    try:
        while True:
            if marker.exists():
                canceled = True
                break
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                timed_out = True
                break
            try:
                proc.wait(timeout=0.1 if remaining is None else min(0.1, remaining))
                break
            except subprocess.TimeoutExpired:
                pass
        if timed_out or canceled:
            _terminate_spawned(proc, job)
    finally:
        for thread in threads:
            thread.join(timeout=2)
    return b"".join(out_chunks), b"".join(err_chunks), timed_out, canceled


def _poll_communicate_streaming(
    proc: subprocess.Popen,
    payload: bytes | None,
    marker: Path | None,
    deadline: float | None,
    job: _WinJobObject | None,
    line_stop_predicate: Callable[[bytes], str | None],
) -> tuple[bytes, bytes, bool, bool, str | None]:
    """Like `_poll_communicate`, but evaluates complete stdout lines and stops on a non-empty reason."""
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    stop_event = threading.Event()
    reason_guard = threading.Lock()
    reason_holder: dict[str, str | None] = {"reason": None}

    def evaluate(line: bytes) -> None:
        try:
            reason = line_stop_predicate(line)
        except Exception:
            return
        if not isinstance(reason, str) or not reason:
            return
        with reason_guard:
            if reason_holder["reason"] is not None:
                return
            reason_holder["reason"] = reason
        stop_event.set()

    def read_stdout() -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        buffer = b""
        stopping = False
        # read1 returns as soon as any bytes are available so the predicate can fire mid-stream.
        read_chunk = getattr(stdout, "read1", None) or stdout.read
        with stdout:
            while True:
                chunk = read_chunk(65536)
                if not chunk:
                    break
                out_chunks.append(chunk)
                if stopping:
                    continue
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    evaluate(line.rstrip(b"\r"))
                    if stop_event.is_set():
                        stopping = True
                        break
        if not stopping and buffer:
            evaluate(buffer.rstrip(b"\r"))

    threads = [
        threading.Thread(target=read_stdout, daemon=True),
        threading.Thread(target=_drain_pipe, args=(proc.stderr, err_chunks), daemon=True),
    ]
    if payload is not None:
        threads.append(threading.Thread(target=_write_stdin, args=(proc, payload), daemon=True))
    for thread in threads:
        thread.start()
    timed_out = canceled = False
    try:
        while True:
            if marker is not None and marker.exists():
                canceled = True
                break
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                timed_out = True
                break
            if stop_event.is_set():
                break
            try:
                proc.wait(timeout=0.1 if remaining is None else min(0.1, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        with reason_guard:
            stopped_reason = reason_holder["reason"]
        if stopped_reason is not None or timed_out or canceled:
            _terminate_spawned(proc, job)
    finally:
        for thread in threads:
            thread.join(timeout=2)
    with reason_guard:
        final_reason = reason_holder["reason"]
    if final_reason is not None:
        timed_out = canceled = False
    return b"".join(out_chunks), b"".join(err_chunks), timed_out, canceled, final_reason


def run_cli(
    argv: list[str],
    *,
    cwd: Path,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
    cancel_file: Path | None = None,
    line_stop_predicate: Callable[[bytes], str | None] | None = None,
) -> RunOutput:
    """Execute a CLI command with stdin piping, UTF-8 capture, timeout, and tree cleanup."""
    kwargs: dict = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True

    t0 = time.perf_counter()
    job: _WinJobObject | None = _WinJobObject()
    assert job is not None
    try:
        proc = subprocess.Popen(argv, **kwargs)
    except OSError as exc:
        job.close()
        raise RelayError("process_spawn_failed", f"Failed to launch {argv[0]}: {exc}") from exc
    if not job.assign(proc.pid):
        job.close()
        job = None  # fall back to taskkill/killpg tree cleanup

    timed_out = False
    canceled = False
    stopped_reason: str | None = None
    marker = cancel_file if cancel_file is not None else active_cancel_file()
    deadline = time.monotonic() + timeout if timeout is not None else None
    payload = stdin_text.encode("utf-8") if stdin_text is not None else None
    try:
        try:
            if line_stop_predicate is not None:
                out_b, err_b, timed_out, canceled, stopped_reason = _poll_communicate_streaming(
                    proc, payload, marker, deadline, job, line_stop_predicate
                )
            elif marker is not None:
                out_b, err_b, timed_out, canceled = _poll_communicate(proc, payload, marker, deadline, job)
            else:
                try:
                    out_b, err_b = proc.communicate(input=payload, timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _terminate_spawned(proc, job)
                    try:
                        out_b, err_b = proc.communicate(timeout=10)
                    except subprocess.TimeoutExpired as exc2:
                        out_b = exc2.stdout or b""
                        err_b = exc2.stderr or b""
        except BaseException:
            _terminate_spawned(proc, job)
            raise
    finally:
        if job is not None:
            job.close()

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
        canceled=canceled,
        stopped_reason=stopped_reason,
    )


@contextlib.contextmanager
def _guard_lock(guard_path: Path, *, deadline: float) -> Iterator[None]:
    """Kernel-backed sidecar mutex (msvcrt.locking / fcntl.flock), auto-released on process death.

    Serializes the brief lockfile metadata critical sections so check-then-act windows
    (create, stale-evict, owner-token unlink) cannot interleave between waiters.
    """
    fd = os.open(str(guard_path), os.O_CREAT | os.O_RDWR)
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_NBLCK"), 1)
                else:
                    import fcntl

                    getattr(fcntl, "flock")(fd, getattr(fcntl, "LOCK_EX") | getattr(fcntl, "LOCK_NB"))
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RelayError("lock_timeout", f"Timed out waiting for lock guard {guard_path}")
                time.sleep(0.02)
        try:
            yield
        finally:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                getattr(msvcrt, "locking")(fd, getattr(msvcrt, "LK_UNLCK"), 1)
            else:
                getattr(fcntl, "flock")(fd, getattr(fcntl, "LOCK_UN"))
    finally:
        os.close(fd)


@contextlib.contextmanager
def file_lock(lock_path: Path, *, timeout: float = 15.0, stale_after: float = 300.0) -> Iterator[None]:
    """Cross-platform atomic lockfile: O_CREAT | O_EXCL plus a kernel guard serializing create/evict/unlink."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    guard_path = lock_path.with_name(lock_path.name + ".guard")
    token = secrets.token_hex(8)
    while True:
        with _guard_lock(guard_path, deadline=deadline):
            if not lock_path.exists() or _try_evict_stale(lock_path, stale_after):
                pid = os.getpid()
                payload: dict[str, Any] = {"pid": pid, "created": time.time(), "token": token}
                born = get_process_born(pid)
                if born is not None:
                    payload["born"] = born
                meta = json.dumps(payload).encode("utf-8")
                try:
                    fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    pass
                else:
                    try:
                        os.write(fd, meta)
                    finally:
                        os.close(fd)
                    break
        if time.monotonic() >= deadline:
            raise RelayError("lock_timeout", f"Timed out waiting for lock {lock_path}")
        time.sleep(0.05)
    try:
        yield
    finally:
        # Under the guard, token check + unlink is atomic: a late releaser can never
        # delete a fresh lock acquired by another waiter after a stale eviction.
        with _guard_lock(guard_path, deadline=time.monotonic() + timeout):
            try:
                info = json.loads(lock_path.read_text(encoding="utf-8"))
                if info.get("token") == token:
                    lock_path.unlink()
            except (OSError, ValueError):
                pass


def _try_evict_stale(lock_path: Path, stale_after: float) -> bool:
    try:
        raw = lock_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    except OSError:
        raw = ""
    try:
        info = json.loads(raw)
        pid = info.get("pid")
        created = float(info.get("created", 0))
        born = info.get("born")
        stale = time.time() - created > stale_after
        if not stale and isinstance(pid, int) and not isinstance(pid, bool):
            if not pid_alive(pid):
                stale = True
            elif born is not None:
                current_born = get_process_born(pid)
                if current_born is not None and not same_born(born, current_born):
                    stale = True
    except (ValueError, TypeError):
        # Partially written or unreadable: only evict if older than 5 seconds.
        try:
            stale = time.time() - lock_path.stat().st_mtime > 5.0
        except OSError:
            return True
    if not stale:
        return False
    # Atomically claim the stale file before unlinking so we never delete a fresh
    # lock another waiter created at the same path between our check and removal.
    stale_tmp = lock_path.with_name(f"{lock_path.name}.stale.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        if lock_path.read_text(encoding="utf-8") != raw:
            return True  # lock changed hands; re-evaluate the new holder
        os.replace(lock_path, stale_tmp)
    except OSError:
        return True  # another waiter already evicted/replaced it
    with contextlib.suppress(OSError):
        stale_tmp.unlink()
    return True
