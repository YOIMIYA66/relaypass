"""Verification-command execution and compact git diff helpers."""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from .core import RelayError
from .policy_worktree import export_worktree_patch as _export_worktree_patch
from .process import _WinJobObject, terminate_tree

GitCallable = Callable[..., subprocess.CompletedProcess[str]]


def _git_lock_args(args: tuple[str, ...]) -> tuple[str, ...]:
    readonly = {"cat-file", "diff", "log", "ls-files", "ls-tree", "rev-parse", "show", "status"}
    command = next((arg for arg in args if not arg.startswith("-")), "")
    return ("--no-optional-locks",) if command in readonly else ()


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *_git_lock_args(args), *args], capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise RelayError("git_timeout", f"git {' '.join(args)} timed out after 30s") from exc


def _git_raw(cwd: Path, *args: str, input: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    # Byte-exact output: text mode would translate CRLF inside patch bodies and corrupt them.
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *_git_lock_args(args), *args], capture_output=True, timeout=30, input=input
        )
    except subprocess.TimeoutExpired as exc:
        raise RelayError("git_timeout", f"git {' '.join(args)} timed out after 30s") from exc


def _norm_rel(path: str) -> str:
    value = path.replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value.lstrip("/")


def _is_git_repo(cwd: Path) -> bool:
    result = _git(cwd, "rev-parse", "--is-inside-work-tree")
    return result.returncode == 0 and result.stdout.strip().lower() == "true"


def _git_head(cwd: Path) -> str | None:
    result = _git(cwd, "rev-parse", "HEAD")
    return result.stdout.strip() if result.returncode == 0 else None


def committed_files_between(cwd: Path, base_head: str, current_head: str) -> list[str]:
    r = _git(cwd, "diff", "--name-status", "-z", base_head, current_head)
    if r.returncode != 0:
        raise RelayError("git_diff_failed", f"git committed-change diff failed: {r.stderr.strip()}")
    tokens = r.stdout.split("\0")
    files: set[str] = set()
    i = 0
    while i < len(tokens):
        status = tokens[i]
        i += 1
        if not status:
            continue
        if i >= len(tokens):
            break
        old_rel = _norm_rel(tokens[i])
        i += 1
        if old_rel:
            files.add(old_rel)
        if status[0] in ("R", "C") and i < len(tokens):
            new_rel = _norm_rel(tokens[i])
            i += 1
            if new_rel:
                files.add(new_rel)
    return sorted(files)


def git_diff_excerpt(
    cwd: Path,
    touched_files: list[str],
    *,
    max_chars: int = 16000,
    base_head: str | None = None,
    git: GitCallable = _git,
    git_head: Callable[[Path], str | None] = _git_head,
    is_git_repo: Callable[[Path], bool] = _is_git_repo,
) -> str:
    """Build a compact diff covering tracked changes and new untracked files."""
    if not is_git_repo(cwd) or not touched_files:
        return ""
    parts: list[str] = []
    base = base_head or git_head(cwd)
    diff_args = ("diff", base, "--", *touched_files) if base else ("diff", "--", *touched_files)
    result = git(cwd, "--literal-pathspecs", *diff_args)
    if result.returncode == 0 and result.stdout.strip():
        parts.append(result.stdout.strip())
    result = git(
        cwd, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", *touched_files
    )
    if result.returncode == 0:
        for rel in result.stdout.split("\0"):
            if not rel:
                continue
            path = cwd / rel
            norm = _norm_rel(rel)
            if path.is_symlink():
                parts.append(f"--- /dev/null\n+++ b/{norm}\n@@ new symlink @@\n+<symlink>")
            elif path.is_file() and path.stat().st_size <= 64 * 1024:
                body = path.read_text(encoding="utf-8", errors="replace")
                lines = "\n".join(f"+{line}" for line in body.splitlines()[:120])
                parts.append(f"--- /dev/null\n+++ b/{norm}\n@@ new file @@\n{lines}")
    combined = "\n\n".join(parts)
    if len(combined) > max_chars:
        return combined[:max_chars] + "\n... [diff truncated; inspect files directly] ..."
    return combined


@dataclass
class VerifyResult:
    passed: bool
    results: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_verify_commands(
    cwd: Path,
    cmds: list[str],
    *,
    timeout: int = 300,
    job_factory: Callable[[], _WinJobObject | None] = _WinJobObject,
    tree_terminator: Callable[[Any], None] = terminate_tree,
) -> VerifyResult:
    """Execute verification commands locally before independent review."""
    results: list[dict[str, Any]] = []
    all_passed = True
    for cmd in cmds:
        started = time.perf_counter()
        timed_out = False
        kwargs: dict[str, Any] = {"cwd": str(cwd), "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        job = job_factory()
        try:
            proc = subprocess.Popen(cmd, shell=True, **kwargs)
        except BaseException:
            if job is not None:
                job.close()
            raise
        if job is not None and not job.assign(proc.pid):
            job.close()
            job = None
        try:
            try:
                out_b, err_b = proc.communicate(timeout=timeout)
                exit_code = proc.returncode
                out_tail = (out_b or b"").decode("utf-8", errors="replace")[-4000:]
                err_tail = (err_b or b"").decode("utf-8", errors="replace")[-4000:]
            except subprocess.TimeoutExpired:
                timed_out = True
                exit_code = -1
                if job is not None:
                    job.terminate()
                    if os.name == "nt":
                        tree_terminator(proc)
                else:
                    tree_terminator(proc)
                try:
                    out_b, err_b = proc.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    out_b, err_b = b"", b""
                out_tail = (out_b or b"").decode("utf-8", errors="replace")[-4000:]
                err_tail = f"Timed out after {timeout}s"
            except BaseException:
                if job is not None:
                    job.terminate()
                else:
                    tree_terminator(proc)
                raise
        finally:
            if job is not None:
                job.close()
        duration_ms = int(round((time.perf_counter() - started) * 1000))
        ok = exit_code == 0 and not timed_out
        all_passed = all_passed and ok
        results.append({
            "command": cmd, "passed": ok, "exit_code": exit_code, "timed_out": timed_out,
            "duration_ms": duration_ms, "stdout_tail": out_tail.strip(), "stderr_tail": err_tail.strip(),
        })
    return VerifyResult(passed=all_passed, results=results)


def format_verify_failure(result: VerifyResult) -> str:
    """Render concise failing verification outputs for worker auto-fix feedback."""
    blocks: list[str] = []
    for item in result.results:
        if item.get("passed"):
            continue
        lines = [f"Command: `{item['command']}` (exit_code={item['exit_code']}, timed_out={item['timed_out']})"]
        if item.get("stdout_tail"):
            lines.append("STDOUT:\n" + item["stdout_tail"][-2000:])
        if item.get("stderr_tail"):
            lines.append("STDERR:\n" + item["stderr_tail"][-2000:])
        blocks.append("\n".join(lines))
    return "\n\n---\n\n".join(blocks)


def export_worktree_patch(
    cwd: Path,
    touched_files: list[str],
    patch_path: Path,
    *,
    base_head: str | None = None,
    git_raw: Callable[..., subprocess.CompletedProcess[bytes]] = _git_raw,
) -> str | None:
    return _export_worktree_patch(cwd, touched_files, patch_path, base_head=base_head, git_raw=git_raw)
