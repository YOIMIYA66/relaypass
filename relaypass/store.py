"""Persistent job/round store, atomic JSON writes, and bounded multi-open concurrency control."""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

from .core import DEFAULT_MAX_CONCURRENT, RelayError, utc_now
from .policy import globs_may_overlap
from .process import file_lock, get_process_born, pid_alive, same_born

JOB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
ADMIN_ROLE = "admin"  # short-lived accept/cancel/revert claim; never counts toward max_concurrent

_T = TypeVar("_T")


def default_state_dir() -> Path:
    env = os.environ.get("RELAYPASS_STATE_DIR")
    if env:
        return Path(env).expanduser().resolve()
    checkout_root = Path(__file__).resolve().parents[1]
    if (checkout_root / "pyproject.toml").is_file():
        return checkout_root / "state"
    # Non-editable install (site-packages): never write job artifacts next to the installed code.
    return Path.home() / ".config" / "relaypass" / "state"


def default_max_concurrent() -> int:
    """Resolve the active-job bound from RELAYPASS_MAX_CONCURRENT (strict integer >= 1)."""
    raw = os.environ.get("RELAYPASS_MAX_CONCURRENT")
    if raw is None or not raw.strip():
        return DEFAULT_MAX_CONCURRENT
    text = raw.strip()
    if not re.fullmatch(r"[+-]?[0-9]+", text):
        raise RelayError("invalid_env", "RELAYPASS_MAX_CONCURRENT must be an integer >= 1")
    value = int(text)
    if value < 1:
        raise RelayError("invalid_env", "RELAYPASS_MAX_CONCURRENT must be an integer >= 1")
    return value


def _cwd_key(cwd: Path) -> str:
    norm = str(cwd.resolve())
    return norm.casefold() if os.name == "nt" or sys.platform == "darwin" else norm


def _retry_sharing_violation(fn: Callable[[], _T], *, attempts: int = 5, delay: float = 0.02) -> _T:
    # Windows raises transient PermissionError when a concurrent reader/writer holds a sharing lock.
    for _ in range(attempts - 1):
        try:
            return fn()
        except PermissionError:
            time.sleep(delay)
    return fn()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        _retry_sharing_violation(lambda: os.replace(tmp, path))
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise


class JobStore:
    """Manages job metadata, per-round artifacts, and bounded parallel active-job slots."""

    def __init__(self, state_dir: Path | None = None, *, max_concurrent: int | None = None):
        if max_concurrent is None:
            resolved_max = default_max_concurrent()
        elif isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int) or max_concurrent < 1:
            raise RelayError("invalid_args", "max_concurrent must be an integer >= 1")
        else:
            resolved_max = max_concurrent
        self.root = (state_dir or default_state_dir()).resolve()
        self.jobs_dir = self.root / "jobs"
        self.active_path = self.root / "active.json"
        self.lock_path = self.root / "active.lock"
        self.max_concurrent = resolved_max
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

    def make_job_id(self, prefix: str = "job") -> str:
        clean = re.sub(r"[^A-Za-z0-9._-]+", "-", prefix.strip()) or "job"
        clean = clean.strip("-.")[:32] or "job"
        stamp = utc_now().replace(":", "").replace("-", "").replace("+0000", "Z").replace("T", "_")
        return f"{clean}-{stamp}-{secrets.token_hex(3)}"

    def validate_job_id(self, job_id: str) -> str:
        if not JOB_ID_RE.fullmatch(job_id):
            raise RelayError("invalid_job_id", f"Invalid job_id {job_id!r}; use [A-Za-z0-9._-]")
        return job_id

    def job_dir(self, job_id: str) -> Path:
        self.validate_job_id(job_id)
        return self.jobs_dir / job_id

    def job_file(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "job.json"

    def cancel_marker_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / ".cancel"

    def round_dir(self, job_id: str, round_index: int) -> Path:
        d = self.job_dir(job_id) / "rounds" / f"round_{round_index:02d}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def create_job(self, job_data: dict[str, Any]) -> dict[str, Any]:
        jid = self.validate_job_id(job_data["job_id"])
        jf = self.job_file(jid)
        if jf.exists():
            raise RelayError("job_exists", f"Job {jid!r} already exists")
        _atomic_write_json(jf, job_data)
        return job_data

    def load_job(self, job_id: str) -> dict[str, Any]:
        jf = self.job_file(job_id)
        if not jf.is_file():
            raise RelayError("job_not_found", f"Job {job_id!r} not found in {self.jobs_dir}")
        return json.loads(_retry_sharing_violation(lambda: jf.read_text(encoding="utf-8")))

    def save_job(self, job_data: dict[str, Any]) -> None:
        jid = self.validate_job_id(job_data["job_id"])
        job_data["updated_at"] = utc_now()
        _atomic_write_json(self.job_file(jid), job_data)

    def list_jobs(self, *, limit: int = 30) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.jobs_dir.is_dir():
            return out
        for p in self.jobs_dir.iterdir():
            jf = p / "job.json"
            if jf.is_file():
                try:
                    out.append(json.loads(_retry_sharing_violation(lambda: jf.read_text(encoding="utf-8"))))
                except (OSError, ValueError):
                    continue
        out.sort(key=lambda j: j.get("updated_at") or j.get("created_at") or "", reverse=True)
        return out[:limit]

    # ---- Bounded multi-open concurrency & write-overlap slots ----

    def _read_active_unlocked(self) -> dict[str, dict[str, Any]]:
        if not self.active_path.is_file():
            return {}
        try:
            raw = json.loads(self.active_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        alive: dict[str, dict[str, Any]] = {}
        for jid, slot in raw.items():
            if not isinstance(slot, dict):
                continue
            pid = slot.get("pid")
            if not isinstance(pid, int) or not pid_alive(pid):
                continue
            recorded_born = slot.get("born")
            current_born = get_process_born(pid)
            if recorded_born is not None and current_born is not None and not same_born(recorded_born, current_born):
                continue
            expires_at = slot.get("expires_at")
            if isinstance(expires_at, (int, float)) and time.time() >= expires_at:
                continue
            alive[jid] = slot
        return alive

    def acquire_slot(
        self,
        job_id: str,
        *,
        cwd: Path,
        role: str,
        allow_globs: list[str],
        stale_after: float | None = None,
    ) -> None:
        """Reserve an active slot with bounded parallelism and write-overlap protection.

        Same-checkout disjoint workers remain permitted: callers depend on it, and git
        snapshots cannot attribute writes per process, so callers own that attribution risk.
        """
        norm_cwd = _cwd_key(cwd)
        with file_lock(self.lock_path):
            active = self._read_active_unlocked()
            if job_id in active:
                raise RelayError("job_already_running", f"Job {job_id!r} is already active (pid={active[job_id].get('pid')})")
            running = [s for s in active.values() if s.get("role") != ADMIN_ROLE]
            if len(running) >= self.max_concurrent:
                raise RelayError(
                    "concurrency_limit",
                    f"Active delegated jobs ({len(running)}) reached max_concurrent={self.max_concurrent}; "
                    f"active={sorted(active)}",
                )
            # Parallel read-only/review jobs are always safe; parallel write jobs on the same cwd
            # are permitted when their --allow globs are disjoint (or run in separate worktrees).
            if role == "worker":
                for other_id, slot in active.items():
                    if slot.get("role") == "worker" and slot.get("cwd_key") == norm_cwd:
                        if globs_may_overlap(allow_globs, slot.get("allow_globs") or []):
                            raise RelayError(
                                "write_overlap",
                                f"Worker {job_id!r} overlaps active worker {other_id!r} on {cwd}; "
                                "use disjoint --allow globs or a separate git worktree.",
                            )
            active[job_id] = {
                "pid": os.getpid(),
                "born": get_process_born(os.getpid()),
                "cwd": str(cwd.resolve()),
                "cwd_key": norm_cwd,
                "role": role,
                "allow_globs": list(allow_globs),
                "started_at": utc_now(),
                "expires_at": time.time() + stale_after if stale_after is not None else None,
            }
            _atomic_write_json(self.active_path, active)

    def get_active_slot(self, job_id: str) -> dict[str, Any] | None:
        """Return the live (pid-alive) slot for a job, or None."""
        with file_lock(self.lock_path):
            return self._read_active_unlocked().get(job_id)

    def has_peer_worker(self, job_id: str, *, cwd: Path) -> bool:
        """True if another live worker slot is currently writing to the same resolved cwd."""
        norm_cwd = _cwd_key(cwd)
        with file_lock(self.lock_path):
            active = self._read_active_unlocked()
            return any(
                other_id != job_id and slot.get("role") == "worker" and slot.get("cwd_key") == norm_cwd
                for other_id, slot in active.items()
            )

    def peer_worker_allow_globs(self, job_id: str, *, cwd: Path) -> list[str]:
        """Allow-globs of other live worker slots sharing the same resolved cwd (disjoint parallel writers)."""
        norm_cwd = _cwd_key(cwd)
        with file_lock(self.lock_path):
            active = self._read_active_unlocked()
            out: list[str] = []
            for other_id, slot in active.items():
                if other_id == job_id:
                    continue
                if slot.get("role") == "worker" and slot.get("cwd_key") == norm_cwd:
                    out.extend(slot.get("allow_globs") or [])
            return out

    @contextlib.contextmanager
    def hold_job(self, job_id: str, *, op: str) -> Iterator[None]:
        """Atomically claim a job for accept/cancel/revert so no round can start or keep running mid-mutation."""
        with file_lock(self.lock_path):
            active = self._read_active_unlocked()
            slot = active.get(job_id)
            if slot is not None:
                raise RelayError(
                    "job_running",
                    f"Job {job_id!r} is currently running (pid={slot.get('pid')}); wait for it to finish before {op}",
                )
            active[job_id] = {
                "pid": os.getpid(),
                "born": get_process_born(os.getpid()),
                "cwd": None,
                "cwd_key": "",
                "role": ADMIN_ROLE,
                "allow_globs": [],
                "started_at": utc_now(),
            }
            _atomic_write_json(self.active_path, active)
        try:
            yield
        finally:
            self.release_slot(job_id, pid=os.getpid())

    def release_slot(self, job_id: str, *, pid: int | None = None) -> None:
        with file_lock(self.lock_path):
            active = self._read_active_unlocked()
            slot = active.get(job_id)
            if slot is not None and (pid is None or slot.get("pid") == pid):
                del active[job_id]
                _atomic_write_json(self.active_path, active)

    def active_slots(self) -> dict[str, dict[str, Any]]:
        with file_lock(self.lock_path):
            active = self._read_active_unlocked()
            _atomic_write_json(self.active_path, active)
            return active
