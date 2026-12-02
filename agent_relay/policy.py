"""Mechanical safety gate: git delta isolation, allow/deny globs, no-commit, and audit-log integrity."""

from __future__ import annotations

import fnmatch
import hashlib
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm_rel(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def _is_git_repo(cwd: Path) -> bool:
    r = _git(cwd, "rev-parse", "--is-inside-work-tree")
    return r.returncode == 0 and r.stdout.strip().lower() == "true"


def _git_head(cwd: Path) -> str | None:
    r = _git(cwd, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


IGNORED_UNTRACKED_CACHE_GLOBS = (
    "__pycache__/**",
    "**/__pycache__/**",
    "*.pyc",
    "**/*.pyc",
    ".pytest_cache/**",
    "**/.pytest_cache/**",
    ".mypy_cache/**",
    "**/.mypy_cache/**",
    ".ruff_cache/**",
    "**/.ruff_cache/**",
)


def _git_status_files(cwd: Path) -> dict[str, dict[str, Any]]:
    """Return {posix_rel_path: {'status': xy, 'sha256': digest_or_none}} for all dirty/untracked files."""
    r = _git(cwd, "status", "--porcelain=v1", "-uall", "-z")
    if r.returncode != 0:
        return {}
    entries: dict[str, dict[str, Any]] = {}
    tokens = r.stdout.split("\0")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok or len(tok) < 4:
            continue
        xy = tok[:2]
        rel = tok[3:]
        # Rename/copy entries consume one extra NUL-separated source path token.
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if i < len(tokens):
                i += 1
        norm = _norm_rel(rel)
        if xy == "??" and matches_any(norm, list(IGNORED_UNTRACKED_CACHE_GLOBS)):
            continue
        full = cwd / norm
        entries[norm] = {
            "status": xy,
            "exists": full.exists(),
            "sha256": _sha256_file(full) if full.is_file() else None,
        }
    return entries


@dataclass
class WorkspaceSnapshot:
    cwd: str
    is_git: bool
    head: str | None
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    audit_logs: dict[str, str | None] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def capture_snapshot(cwd: Path, *, audit_logs: list[str] | None = None) -> WorkspaceSnapshot:
    """Capture workspace git HEAD, dirty/untracked file hashes, and protected audit-log hashes."""
    is_git = _is_git_repo(cwd)
    head = _git_head(cwd) if is_git else None
    files = _git_status_files(cwd) if is_git else {}
    audits: dict[str, str | None] = {}
    for rel in audit_logs or []:
        norm = _norm_rel(rel)
        audits[norm] = _sha256_file(cwd / norm)
    return WorkspaceSnapshot(cwd=str(cwd.resolve()), is_git=is_git, head=head, files=files, audit_logs=audits)


def compute_delta(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> list[str]:
    """Return sorted list of files created, modified, or deleted between two snapshots."""
    touched: set[str] = set()
    all_keys = set(before.files) | set(after.files)
    for k in all_keys:
        if before.files.get(k) != after.files.get(k):
            touched.add(k)
    return sorted(touched)


def matches_any(rel_path: str, globs: list[str]) -> bool:
    """Match a POSIX relative path against glob patterns (supports ** and plain directory prefixes)."""
    norm = _norm_rel(rel_path)
    for raw in globs:
        pat = _norm_rel(raw)
        if not pat:
            continue
        if pat.endswith("/") and norm.startswith(pat):
            return True
        if fnmatch.fnmatchcase(norm, pat):
            return True
        # Handle '**/' prefix convenience (e.g. 'tests/**/*.py' matching 'tests/foo.py')
        if "/**/" in pat and fnmatch.fnmatchcase(norm, pat.replace("/**/", "/")):
            return True
        if pat.endswith("/**") and (norm == pat[:-3] or norm.startswith(pat[:-2])):
            return True
    return False


def globs_may_overlap(a: list[str], b: list[str]) -> bool:
    """Conservative check whether two write-allowlist glob sets could touch the same path."""
    if not a or not b:
        return True  # Unrestricted write scope overlaps everything

    def _expand_dir(p: str) -> str:
        n = _norm_rel(p)
        return f"{n}**" if n.endswith("/") else n

    for pa in a:
        na = _expand_dir(pa)
        for pb in b:
            nb = _expand_dir(pb)
            if na == nb:
                return True
            if fnmatch.fnmatchcase(na, nb) or fnmatch.fnmatchcase(nb, na):
                return True
            # Compare non-wildcard prefixes conservatively
            pre_a = na.split("*")[0].split("?")[0].split("[")[0]
            pre_b = nb.split("*")[0].split("?")[0].split("[")[0]
            if not pre_a or not pre_b:
                return True
            if pre_a.startswith(pre_b) or pre_b.startswith(pre_a):
                if ("*" in na or "?" in na or "[" in na) or ("*" in nb or "?" in nb or "[" in nb):
                    return True
    return False


@dataclass
class GateResult:
    passed: bool
    touched_files: list[str]
    violations: list[str]
    head_before: str | None
    head_after: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_gate(
    before: WorkspaceSnapshot,
    after: WorkspaceSnapshot,
    *,
    role: str,
    allow_globs: list[str] | None = None,
    deny_globs: list[str] | None = None,
    forbid_commit: bool = True,
    allow_non_git: bool = False,
) -> GateResult:
    """Enforce mechanical post-round invariants."""
    violations: list[str] = []
    touched = compute_delta(before, after)

    if not before.is_git and not allow_non_git and (allow_globs or deny_globs or role in ("reviewer", "readonly")):
        violations.append(
            "Workspace is not a git repository; cannot mechanically enforce file-scope/read-only gates "
            "(initialize git or pass --allow-non-git to opt out)"
        )

    if before.is_git and forbid_commit and before.head != after.head:
        violations.append(
            f"Unauthorized git commit/HEAD change: before={before.head} after={after.head}"
        )

    for rel, before_hash in before.audit_logs.items():
        after_hash = after.audit_logs.get(rel)
        if before_hash != after_hash:
            violations.append(
                f"Protected audit log changed during run: {rel} (before={before_hash}, after={after_hash})"
            )

    if role in ("reviewer", "readonly"):
        if touched:
            violations.append(
                f"Read-only role '{role}' modified workspace files: {', '.join(touched[:10])}"
            )
    else:
        allow = allow_globs or []
        deny = deny_globs or []
        for path in touched:
            if deny and matches_any(path, deny):
                violations.append(f"Modified forbidden path: {path}")
            elif allow and not matches_any(path, allow):
                violations.append(f"Modified path outside --allow whitelist: {path}")

    return GateResult(
        passed=not violations,
        touched_files=touched,
        violations=violations,
        head_before=before.head,
        head_after=after.head,
    )


def git_diff_excerpt(cwd: Path, touched_files: list[str], *, max_chars: int = 16000) -> str:
    """Build a compact diff covering both staged and unstaged tracked changes plus new untracked files."""
    if not _is_git_repo(cwd) or not touched_files:
        return ""
    parts: list[str] = []
    has_head = _git_head(cwd) is not None
    diff_args = ("diff", "HEAD", "--", *touched_files) if has_head else ("diff", "--", *touched_files)
    r = _git(cwd, *diff_args)
    if r.returncode == 0 and r.stdout.strip():
        parts.append(r.stdout.strip())
    # Include newly created untracked files so reviewers can inspect them too.
    r_un = _git(cwd, "ls-files", "--others", "--exclude-standard", "--", *touched_files)
    if r_un.returncode == 0:
        for rel in [x.strip() for x in r_un.stdout.splitlines() if x.strip()]:
            fp = cwd / rel
            if fp.is_file() and fp.stat().st_size <= 64 * 1024:
                body = fp.read_text(encoding="utf-8", errors="replace")
                lines = "\n".join(f"+{ln}" for ln in body.splitlines()[:120])
                parts.append(f"--- /dev/null\n+++ b/{_norm_rel(rel)}\n@@ new file @@\n{lines}")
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


def run_verify_commands(cwd: Path, cmds: list[str], *, timeout: int = 300) -> VerifyResult:
    """Execute verification commands locally before spending independent reviewer credits."""
    results: list[dict[str, Any]] = []
    all_passed = True
    for cmd in cmds:
        t0 = time.perf_counter()
        timed_out = False
        try:
            r = subprocess.run(
                cmd,
                shell=True,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            exit_code = r.returncode
            out_tail = (r.stdout or "")[-4000:]
            err_tail = (r.stderr or "")[-4000:]
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = -1
            out_tail = (exc.stdout or "")[-4000:] if isinstance(exc.stdout, str) else ""
            err_tail = f"Timed out after {timeout}s"
        duration_ms = int(round((time.perf_counter() - t0) * 1000))
        ok = (exit_code == 0) and not timed_out
        if not ok:
            all_passed = False
        results.append({
            "command": cmd,
            "passed": ok,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "duration_ms": duration_ms,
            "stdout_tail": out_tail.strip(),
            "stderr_tail": err_tail.strip(),
        })
    return VerifyResult(passed=all_passed, results=results)


def format_verify_failure(vr: VerifyResult) -> str:
    """Render concise failing verification command outputs for worker auto-fix feedback."""
    blocks: list[str] = []
    for item in vr.results:
        if item.get("passed"):
            continue
        lines = [f"Command: `{item['command']}` (exit_code={item['exit_code']}, timed_out={item['timed_out']})"]
        if item.get("stdout_tail"):
            lines.append("STDOUT:\n" + item["stdout_tail"][-2000:])
        if item.get("stderr_tail"):
            lines.append("STDERR:\n" + item["stderr_tail"][-2000:])
        blocks.append("\n".join(lines))
    return "\n\n---\n\n".join(blocks)
