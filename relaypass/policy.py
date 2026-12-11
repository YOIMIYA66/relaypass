"""Mechanical safety gate: git delta isolation, allow/deny globs, no-commit, and audit-log integrity."""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from .core import RelayError
from .process import _WinJobObject, terminate_tree

MAX_HASH_FILE_BYTES = 16 * 1024 * 1024


def _sha256_file(path: Path) -> str | None:
    if path.is_symlink():
        target = f"symlink:{os.readlink(path)}".encode("utf-8", errors="surrogateescape")
        return hashlib.sha256(target).hexdigest()
    if not path.is_file():
        return None
    st = path.stat()
    if st.st_size > MAX_HASH_FILE_BYTES:
        return f"stat:{st.st_mode}:{st.st_size}:{st.st_mtime_ns}"
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm_rel(path: str) -> str:
    s = path.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


_READONLY_GIT_COMMANDS = frozenset({"cat-file", "diff", "log", "ls-files", "ls-tree", "rev-parse", "show", "status"})


def _git_lock_args(args: tuple[str, ...]) -> tuple[str, ...]:
    command = next((arg for arg in args if not arg.startswith("-")), "")
    return ("--no-optional-locks",) if command in _READONLY_GIT_COMMANDS else ()


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *_git_lock_args(args), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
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


def _is_git_repo(cwd: Path) -> bool:
    r = _git(cwd, "rev-parse", "--is-inside-work-tree")
    return r.returncode == 0 and r.stdout.strip().lower() == "true"


def _git_head(cwd: Path) -> str | None:
    r = _git(cwd, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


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


IGNORED_UNTRACKED_CACHE_GLOBS = (
    "__pycache__/*.pyc",
    "**/__pycache__/*.pyc",
    "__pycache__/*.pyo",
    "**/__pycache__/*.pyo",
    "*.pyc",
    "**/*.pyc",
    "*.pyo",
    "**/*.pyo",
    ".pytest_cache/**",
    "**/.pytest_cache/**",
    ".mypy_cache/**",
    "**/.mypy_cache/**",
    ".ruff_cache/**",
    "**/.ruff_cache/**",
)


def _status_entry(full: Path, xy: str) -> dict[str, Any]:
    return {
        "status": xy,
        "exists": full.exists(),
        "sha256": _sha256_file(full) if full.is_symlink() or full.is_file() else None,
    }


def _git_status_files(cwd: Path) -> dict[str, dict[str, Any]]:
    """Return {posix_rel_path: {'status': xy, 'sha256': digest_or_none}} for all dirty/untracked files."""
    r = _git(cwd, "status", "--porcelain=v1", "-uall", "-z")
    if r.returncode != 0:
        raise RelayError("git_status_failed", f"git status failed: {r.stderr.strip()}")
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
                src_rel = _norm_rel(tokens[i])
                i += 1
                if src_rel and src_rel not in entries:
                    entries[src_rel] = _status_entry(cwd / src_rel, f"{xy}:src")
        norm = _norm_rel(rel)
        if xy == "??" and matches_any(norm, list(IGNORED_UNTRACKED_CACHE_GLOBS)):
            continue
        entries[norm] = _status_entry(cwd / norm, xy)
    return entries


def _git_index_flags(cwd: Path) -> dict[str, str]:
    """Return {rel_path: flag} for index entries hidden from status (assume-unchanged / skip-worktree)."""
    r = _git(cwd, "ls-files", "-v", "-z")
    if r.returncode != 0:
        raise RelayError("git_status_failed", f"git ls-files failed: {r.stderr.strip()}")
    flags: dict[str, str] = {}
    for tok in r.stdout.split("\0"):
        if len(tok) >= 3 and tok[1] == " ":
            flag, rel = tok[0], tok[2:]
            if flag.islower() or flag == "S":
                flags[_norm_rel(rel)] = flag
    return flags


def _git_ignored_deny_files(cwd: Path, deny_globs: list[str]) -> dict[str, dict[str, Any]]:
    r = _git(cwd, "--literal-pathspecs", "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
    if r.returncode != 0:
        raise RelayError("git_status_failed", f"git ignored-file status failed: {r.stderr.strip()}")
    norms = [_norm_rel(rel) for rel in r.stdout.split("\0") if rel]
    return {norm: _status_entry(cwd / norm, "!!") for norm in norms if matches_any(norm, deny_globs)}


def _hash_git_path(cwd: Path, raw: str) -> str | None:
    p = Path(raw.strip())
    return _sha256_file(p if p.is_absolute() else cwd / p)


def _git_path_hash(cwd: Path, git_rel: str) -> str | None:
    r = _git(cwd, "rev-parse", "--git-path", git_rel)
    return _hash_git_path(cwd, r.stdout) if r.returncode == 0 else None


def _join_config_hash(cfg: str | None, wt_cfg: str | None) -> str | None:
    if cfg is None and wt_cfg is None:
        return None
    return f"{cfg or ''}:{wt_cfg or ''}"


def _git_config_hash(cwd: Path, *, shared_only: bool = False) -> str | None:
    cfg = _git_path_hash(cwd, "config")
    return cfg if shared_only else _join_config_hash(cfg, _git_path_hash(cwd, "config.worktree"))


def _git_repo_meta(cwd: Path) -> tuple[bool, str | None, str | None]:
    """Batch the work-tree check and the exclude/config path lookups into a single rev-parse call."""
    path_args = [arg for git_rel in ("info/exclude", "config", "config.worktree") for arg in ("--git-path", git_rel)]
    r = _git(cwd, "rev-parse", "--is-inside-work-tree", *path_args)
    lines = r.stdout.splitlines()
    if r.returncode != 0 or len(lines) < 4 or lines[0].strip().lower() != "true":
        return False, None, None
    exclude_hash, cfg, wt_cfg = [_hash_git_path(cwd, line) for line in lines[1:4]]
    return True, exclude_hash, _join_config_hash(cfg, wt_cfg)


@dataclass
class WorkspaceSnapshot:
    cwd: str
    is_git: bool
    head: str | None
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    audit_logs: dict[str, str | None] = field(default_factory=dict)
    index_flags: dict[str, str] = field(default_factory=dict)
    exclude_hash: str | None = None
    config_hash: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkspaceSnapshot:
        return cls(
            cwd=str(data.get("cwd") or ""),
            is_git=bool(data.get("is_git", False)),
            head=data.get("head"),
            files=dict(data.get("files") or {}),
            audit_logs=dict(data.get("audit_logs") or {}),
            index_flags=dict(data.get("index_flags") or {}),
            exclude_hash=data.get("exclude_hash"),
            config_hash=data.get("config_hash"),
        )


def capture_snapshot(
    cwd: Path, *, audit_logs: list[str] | None = None, deny_globs: list[str] | None = None
) -> WorkspaceSnapshot:
    """Capture workspace git HEAD, dirty/untracked file hashes, and protected audit-log hashes."""
    is_git, exclude_hash, config_hash = _git_repo_meta(cwd)
    head, files, index_flags = None, {}, {}
    if is_git:
        calls = [(_git_head, (cwd,)), (_git_status_files, (cwd,)), (_git_index_flags, (cwd,))]
        if deny_globs:
            calls.append((_git_ignored_deny_files, (cwd, deny_globs)))
        # Results are collected in submission order so git failures surface in the former sequential order.
        with ThreadPoolExecutor(max_workers=4) as pool:
            head, files, index_flags, *ignored = [f.result() for f in [pool.submit(fn, *args) for fn, args in calls]]
        for rel, flag in index_flags.items():
            if rel not in files:
                files[rel] = _status_entry(cwd / rel, f"idx:{flag}")
        for extra in ignored:
            files.update(extra)
    audits = {norm: _sha256_file(cwd / norm) for norm in map(_norm_rel, audit_logs or [])}
    return WorkspaceSnapshot(
        cwd=str(cwd.resolve()), is_git=is_git, head=head, files=files, audit_logs=audits,
        index_flags=index_flags, exclude_hash=exclude_hash, config_hash=config_hash,
    )


def find_nonfile_drift(cwd: Path, baseline: dict[str, Any], *, shared_only: bool = False) -> list[str]:
    """Return remaining git metadata and protected audit-log drift from a stored baseline."""
    drift: list[str] = []
    if _is_git_repo(cwd):
        if not shared_only and "index_flags" in baseline:
            before_flags = dict(baseline.get("index_flags") or {})
            after_flags = _git_index_flags(cwd)
            hidden = sorted(k for k in set(before_flags) | set(after_flags) if before_flags.get(k) != after_flags.get(k))
            if hidden:
                drift.append(f"Git index assume-unchanged/skip-worktree flags still differ from baseline: {', '.join(hidden[:10])}")
        if "exclude_hash" in baseline and baseline.get("exclude_hash") != _git_path_hash(cwd, "info/exclude"):
            drift.append("Git exclude file (.git/info/exclude) still differs from baseline")
        before_config = baseline.get("config_hash")
        if shared_only and before_config is not None:
            before_config = before_config.split(":", 1)[0]
        if before_config is not None and before_config != _git_config_hash(cwd, shared_only=shared_only):
            name = ".git/config" if shared_only else ".git/config/config.worktree"
            drift.append(f"Git config file ({name}) still differs from baseline")
    if not shared_only:
        for rel, before_hash in (baseline.get("audit_logs") or {}).items():
            if before_hash != _sha256_file(cwd / rel):
                drift.append(f"Protected audit log still differs from baseline: {rel}")
    return drift


def filter_peer_delta(
    touched: list[str],
    *,
    role: str,
    allow_globs: list[str] | None = None,
    deny_globs: list[str] | None = None,
    ignore_peer_globs: list[str] | None = None,
) -> list[str]:
    """Exclude edits inside active parallel peers' disjoint allow scopes without hiding own-allow or denied files."""
    if not ignore_peer_globs:
        return list(touched)
    allow = allow_globs or []
    deny = deny_globs or []
    if role in ("reviewer", "readonly"):
        return [p for p in touched if not matches_any(p, ignore_peer_globs)]
    return [
        p
        for p in touched
        if not (matches_any(p, ignore_peer_globs) and not matches_any(p, allow) and not matches_any(p, deny))
    ]


def compute_delta(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> list[str]:
    """Return sorted list of files created, modified, or deleted between two snapshots."""
    touched: set[str] = set()
    all_keys = set(before.files) | set(after.files)
    for k in all_keys:
        if before.files.get(k) != after.files.get(k):
            touched.add(k)
    return sorted(touched)


def matches_any(rel_path: str, globs: list[str]) -> bool:
    """Match a POSIX relative path against segment-aware globs (* stays within one segment, ** spans directories)."""
    norm = _norm_rel(rel_path)
    if os.name == "nt":
        norm = norm.casefold()
    for raw in globs:
        pat = _norm_rel(raw)
        if os.name == "nt":
            pat = pat.casefold()
        if not pat:
            continue
        if pat.endswith("/") and norm.startswith(pat):
            return True
        if _glob_regex(pat).match(norm):
            return True
        if pat.endswith("/**") and norm == pat[:-3]:
            return True
    return False


@lru_cache(maxsize=1024)
def _glob_regex(pat: str) -> re.Pattern[str]:
    out: list[str] = []
    i, n = 0, len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            j = i
            while j < n and pat[j] == "*":
                j += 1
            if j - i >= 2:
                if pat[j : j + 1] == "/":
                    out.append("(?:[^/]+/)*")  # '**/' matches zero or more directories
                    i = j + 1
                else:
                    out.append(".*")
                    i = j
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pat[j] in "!^":
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape("["))
                i += 1
            else:
                cls = pat[i + 1 : j].replace("\\", r"\\")
                if cls.startswith("!"):
                    cls = "^/" + cls[1:]
                elif cls.startswith("^"):
                    cls = "\\^" + cls[1:]
                out.append(f"[{cls}]")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    # DOTALL: '**' must also span newline-containing POSIX filenames; bare '.' only
    # ever comes from the '**' translation (segment wildcards use [^/] classes).
    return re.compile("".join(out) + r"\Z", re.DOTALL)


def globs_may_overlap(a: list[str], b: list[str]) -> bool:
    """Conservative check whether two write-allowlist glob sets could touch the same path."""
    if not a or not b:
        return True  # Unrestricted write scope overlaps everything

    def _expand_dir(p: str) -> str:
        n = _norm_rel(p)
        if os.name == "nt":
            n = n.casefold()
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
    ignore_peer_globs: list[str] | None = None,
    touched_override: list[str] | None = None,
) -> GateResult:
    """Enforce mechanical post-round invariants."""
    violations: list[str] = []
    if touched_override is not None:
        touched = sorted(set(touched_override))
    else:
        touched = filter_peer_delta(
            compute_delta(before, after),
            role=role,
            allow_globs=allow_globs,
            deny_globs=deny_globs,
            ignore_peer_globs=ignore_peer_globs,
        )

    if not before.is_git and not allow_non_git and (allow_globs or deny_globs or role in ("reviewer", "readonly")):
        violations.append(
            "Workspace is not a git repository; cannot mechanically enforce file-scope/read-only gates "
            "(initialize git or pass --allow-non-git to opt out)"
        )

    if before.is_git and forbid_commit and before.head != after.head:
        violations.append(
            f"Unauthorized git commit/HEAD change: before={before.head} after={after.head}"
        )

    if before.is_git:
        hidden = sorted(k for k in set(before.index_flags) | set(after.index_flags) if before.index_flags.get(k) != after.index_flags.get(k))
        if hidden:
            violations.append(f"Git index assume-unchanged/skip-worktree flags changed during run: {', '.join(hidden[:10])}")
        if before.exclude_hash != after.exclude_hash:
            violations.append("Git exclude file (.git/info/exclude) changed during run")
        if before.config_hash is not None and before.config_hash != after.config_hash:
            violations.append("Git config file (.git/config) changed during run")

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


def git_diff_excerpt(
    cwd: Path, touched_files: list[str], *, max_chars: int = 16000, base_head: str | None = None
) -> str:
    """Build a compact diff covering both staged and unstaged tracked changes plus new untracked files."""
    if not _is_git_repo(cwd) or not touched_files:
        return ""
    parts: list[str] = []
    base = base_head or _git_head(cwd)
    diff_args = ("diff", base, "--", *touched_files) if base else ("diff", "--", *touched_files)
    r = _git(cwd, "--literal-pathspecs", *diff_args)
    if r.returncode == 0 and r.stdout.strip():
        parts.append(r.stdout.strip())
    # Include newly created untracked files so reviewers can inspect them too.
    r_un = _git(
        cwd, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", *touched_files
    )
    if r_un.returncode == 0:
        for rel in r_un.stdout.split("\0"):
            if not rel:
                continue
            fp = cwd / rel
            norm = _norm_rel(rel)
            if fp.is_symlink():
                parts.append(f"--- /dev/null\n+++ b/{norm}\n@@ new symlink @@\n+<symlink>")
            elif fp.is_file() and fp.stat().st_size <= 64 * 1024:
                body = fp.read_text(encoding="utf-8", errors="replace")
                lines = "\n".join(f"+{ln}" for ln in body.splitlines()[:120])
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


def run_verify_commands(cwd: Path, cmds: list[str], *, timeout: int = 300) -> VerifyResult:
    """Execute verification commands locally before spending independent reviewer credits."""
    results: list[dict[str, Any]] = []
    all_passed = True
    for cmd in cmds:
        t0 = time.perf_counter()
        timed_out = False
        kwargs: dict[str, Any] = {"cwd": str(cwd), "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        job = _WinJobObject()
        try:
            proc = subprocess.Popen(cmd, shell=True, **kwargs)
        except BaseException:
            job.close()
            raise
        if not job.assign(proc.pid):
            job.close()
            job = None  # fall back to taskkill/killpg tree cleanup
        try:
            try:
                out_b, err_b = proc.communicate(timeout=timeout)
                exit_code = proc.returncode
                out_tail = (out_b or b"").decode("utf-8", errors="replace")[-4000:]
                err_tail = (err_b or b"").decode("utf-8", errors="replace")[-4000:]
            except subprocess.TimeoutExpired:
                timed_out = True
                exit_code = -1
                # Kill the whole tree (shell + grandchildren) before draining pipes,
                # even when the direct shell already exited.
                if job is not None:
                    job.terminate()
                    if os.name == "nt":
                        terminate_tree(proc)
                else:
                    terminate_tree(proc)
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
                    terminate_tree(proc)
                raise
        finally:
            if job is not None:
                job.close()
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


def _force_rm_readonly(func: Any, path: str, exc_info: Any) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def create_worktree(source_cwd: Path, worktree_path: Path) -> dict[str, str]:
    """Create an isolated detached git worktree at HEAD for conflict-free parallel writes."""
    src = source_cwd.resolve()
    if not _is_git_repo(src):
        raise RelayError("worktree_requires_git", f"--worktree requires a git repository: {src}")
    head = _git_head(src)
    if not head:
        raise RelayError("worktree_requires_commit", f"--worktree requires at least one commit in {src}")
    wt = worktree_path.resolve()
    wt.parent.mkdir(parents=True, exist_ok=True)
    if wt.exists():
        raise RelayError("worktree_exists", f"Worktree path already exists: {wt}")
    r = _git(src, "worktree", "add", "--detach", str(wt), head)
    if r.returncode != 0:
        raise RelayError("worktree_create_failed", f"git worktree add failed: {(r.stderr or r.stdout)[:400]}")
    return {"source_cwd": str(src), "worktree_path": str(wt), "base_head": head}


def remove_worktree(source_cwd: Path, worktree_path: Path) -> bool:
    """Cleanly remove an isolated git worktree and prune stale worktree metadata."""
    src = source_cwd.resolve()
    wt = worktree_path.resolve()
    existed = wt.exists()
    if _is_git_repo(src):
        _git(src, "worktree", "remove", "--force", str(wt))
        _git(src, "worktree", "prune")
    if wt.exists():
        shutil.rmtree(wt, onerror=_force_rm_readonly)
        if _is_git_repo(src):
            _git(src, "worktree", "prune")
    return existed and not wt.exists()


def _normalize_new_file_header(block: bytes) -> bytes:
    # Some git versions emit `diff --git a//dev/null b/<rel>`; derive a/<rel> from the `+++` line.
    first, sep, rest = block.partition(b"\n")
    plus = next((ln for ln in rest.split(b"\n") if ln.startswith(b"+++ b/")), None)
    if plus and (first.startswith(b"diff --git a//dev/null ") or first.startswith(b"diff --git a/dev/null ")):
        name = plus[4:].rstrip(b"\t")
        first = b"diff --git a/" + name[2:] + b" " + name
    return first + sep + rest


def _empty_tree_hash(cwd: Path) -> str | None:
    r = _git_raw(cwd, "hash-object", "-t", "tree", "--stdin", input=b"")
    return r.stdout.decode("ascii", errors="replace").strip() if r.returncode == 0 else None


def export_worktree_patch(
    cwd: Path, touched_files: list[str], patch_path: Path, *, base_head: str | None = None
) -> str | None:
    """Write a complete, untruncated, `git apply`-valid patch covering tracked and new untracked touched files."""
    if not touched_files or not _is_git_repo(cwd):
        return None
    touched = sorted({_norm_rel(p) for p in touched_files if _norm_rel(p)})
    if not touched:
        return None
    parts: list[bytes] = []
    # Without HEAD, diff against the empty tree so staged files are not silently omitted.
    base = base_head or _git_head(cwd) or _empty_tree_hash(cwd)
    tracked_args = ("diff", "--binary", "--no-color") + ((base,) if base else ()) + ("--", *touched)
    r = _git_raw(cwd, "--literal-pathspecs", *tracked_args)
    if r.returncode != 0:
        error = r.stderr.decode("utf-8", errors="replace").strip()
        raise RelayError("worktree_patch_failed", f"git tracked diff failed: {error}")
    if r.stdout.strip():
        parts.append(r.stdout)
    r_un = _git_raw(cwd, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", *touched)
    if r_un.returncode != 0:
        error = r_un.stderr.decode("utf-8", errors="replace").strip()
        raise RelayError("worktree_patch_failed", f"git untracked-file listing failed: {error}")
    for raw_rel in [x for x in r_un.stdout.split(b"\0") if x]:
        rel = raw_rel.decode("utf-8", errors="replace")
        if not (cwd / rel).is_file():
            continue
        # git diff --no-index exits 1 when differences exist, which is expected here.
        r_new = _git_raw(cwd, "--literal-pathspecs", "diff", "--no-index", "--binary", "--no-color", "--", "/dev/null", rel)
        if r_new.returncode not in (0, 1):
            error = r_new.stderr.decode("utf-8", errors="replace").strip()
            raise RelayError("worktree_patch_failed", f"git untracked diff failed for {rel}: {error}")
        if r_new.stdout.strip():
            parts.append(_normalize_new_file_header(r_new.stdout))
    if not parts:
        return None
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    payload = b"".join(p if p.endswith(b"\n") else p + b"\n" for p in parts)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{patch_path.name}.", dir=patch_path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
        os.replace(tmp_path, patch_path)
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
    return str(patch_path)


def _git_index_entries(cwd: Path, rel: str) -> list[dict[str, str]]:
    r = _git(cwd, "--literal-pathspecs", "ls-files", "--stage", "-z", "--", rel)
    if r.returncode != 0:
        raise RelayError("git_status_failed", f"git index inspection failed for {rel}: {r.stderr.strip()}")
    entries: list[dict[str, str]] = []
    for token in r.stdout.split("\0"):
        metadata, sep, _ = token.partition("\t")
        parts = metadata.split()
        if sep and len(parts) == 3:
            entries.append({"mode": parts[0], "oid": parts[1], "stage": parts[2]})
    return entries


def backup_pre_dirty_files(cwd: Path, snapshot: WorkspaceSnapshot, backup_dir: Path, *, max_bytes: int = 2 * 1024 * 1024) -> dict[str, Any]:
    """Snapshot exact pre-job bytes of already-dirty/untracked files so `revert` never clobbers unrelated WIP."""
    manifest: dict[str, Any] = {}
    if not snapshot.files:
        return manifest
    backup_dir.mkdir(parents=True, exist_ok=True)
    for idx, (rel, meta) in enumerate(sorted(snapshot.files.items())):
        fp = cwd / rel
        index_entries = _git_index_entries(cwd, rel) if snapshot.is_git else []
        if fp.is_symlink():
            manifest[rel] = {"existed": True, "backup": None, "symlink": True, "index": index_entries}
            continue
        if not fp.is_file():
            manifest[rel] = {"existed": False, "backup": None, "index": index_entries}
            continue
        size = fp.stat().st_size
        if size > max_bytes:
            manifest[rel] = {"existed": True, "backup": None, "too_large": True, "index": index_entries}
            continue
        bname = f"b{idx:04d}.bin"
        shutil.copy2(fp, backup_dir / bname)
        manifest[rel] = {"existed": True, "backup": bname, "index": index_entries}
    (backup_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


def _in_git_head(cwd: Path, rel: str) -> bool:
    r = _git(cwd, "--literal-pathspecs", "ls-tree", "-z", "--name-only", "HEAD", "--", rel)
    return r.returncode == 0 and bool(r.stdout.strip("\0"))


def _parent_within_cwd(cwd: Path, target: Path) -> bool:
    root = cwd.resolve()
    anc = target.parent
    while not anc.exists() and not anc.is_symlink():
        if anc == anc.parent:
            return False
        anc = anc.parent
    return anc.resolve().is_relative_to(root)


def _restore_index_entries(cwd: Path, rel: str, entries: list[dict[str, str]]) -> None:
    cleared = _git(cwd, "--literal-pathspecs", "update-index", "--force-remove", "--", rel)
    if cleared.returncode != 0:
        raise RelayError("git_index_restore_failed", f"git index clear failed for {rel}: {cleared.stderr.strip()}")
    if not entries:
        return
    payload = "".join(f"{entry['mode']} {entry['oid']} {entry['stage']}\t{rel}\n" for entry in entries)
    restored = _git_raw(
        cwd,
        "--literal-pathspecs",
        "update-index",
        "--index-info",
        input=payload.encode("utf-8", errors="surrogateescape"),
    )
    if restored.returncode != 0:
        error = restored.stderr.decode("utf-8", errors="replace").strip()
        raise RelayError("git_index_restore_failed", f"git index restore failed for {rel}: {error}")


def _restore_pre_dirty_index(cwd: Path, rel: str, binfo: dict[str, Any], initial_meta: dict[str, Any]) -> None:
    if "index" in binfo:
        _restore_index_entries(cwd, rel, list(binfo.get("index") or []))
        return
    initially_unstaged = str((initial_meta or {}).get("status") or "  ")[:1] in (" ", "?")
    if initially_unstaged:
        _git(cwd, "--literal-pathspecs", "reset", "-q", "HEAD", "--", rel)
    elif _git(cwd, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", rel).returncode != 0:
        if _in_git_head(cwd, rel):
            _git(cwd, "--literal-pathspecs", "reset", "-q", "HEAD", "--", rel)


def revert_touched_files(
    cwd: Path,
    touched_files: list[str],
    initial_snapshot: dict[str, Any],
    backup_dir: Path | None = None,
) -> dict[str, list[str]]:
    """Safely undo ONLY files touched by a job without touching unrelated dirty/untracked files."""
    restored: list[str] = []
    deleted: list[str] = []
    skipped: list[str] = []

    is_git = _is_git_repo(cwd)
    init_head = (initial_snapshot or {}).get("head")
    if is_git and init_head:
        cur_head = _git_head(cwd)
        if cur_head and cur_head != init_head:
            skipped.append(
                f"HEAD changed since job start ({init_head[:12]} -> {cur_head[:12]}); automatic git reset skipped "
                "(inspect git log and reset manually; uncommitted files checked against current HEAD)"
            )

    if not touched_files:
        return {"restored": restored, "deleted": deleted, "skipped": skipped}

    init_files = (initial_snapshot or {}).get("files") or {}
    backup_manifest: dict[str, Any] = {}
    if backup_dir and (backup_dir / "manifest.json").is_file():
        try:
            backup_manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            backup_manifest = {}

    for raw in touched_files:
        rel = _norm_rel(raw)
        target = cwd / rel
        if not _parent_within_cwd(cwd, target):
            skipped.append(f"{rel} (parent path escapes workspace via symlink)")
            continue
        if rel in init_files:
            # File was already dirty/untracked before this job started: restore from pre-job backup.
            binfo = backup_manifest.get(rel)
            if binfo and binfo.get("existed") is False:
                if target.is_symlink() or target.is_file():
                    try:
                        target.unlink()
                    except OSError as exc:
                        skipped.append(f"{rel} ({exc})")
                        continue
                    deleted.append(rel)
                elif not target.exists():
                    deleted.append(rel)
                else:
                    skipped.append(f"{rel} (replaced by non-file)")
                    continue
                if is_git:
                    try:
                        _restore_pre_dirty_index(cwd, rel, binfo, init_files[rel] or {})
                    except RelayError as exc:
                        skipped.append(f"{rel} ({exc.message})")
            elif binfo and binfo.get("backup") and backup_dir and (backup_dir / binfo["backup"]).is_file():
                try:
                    if target.is_symlink():
                        # Unlink worker-planted symlink first so copy2 never writes outside the repo.
                        target.unlink()
                    elif target.is_dir():
                        skipped.append(f"{rel} (replaced by directory)")
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(backup_dir / binfo["backup"], target)
                except OSError as exc:
                    skipped.append(f"{rel} ({exc})")
                    continue
                restored.append(rel)
                if is_git:
                    try:
                        _restore_pre_dirty_index(cwd, rel, binfo, init_files[rel] or {})
                    except RelayError as exc:
                        skipped.append(f"{rel} ({exc.message})")
            else:
                skipped.append(f"{rel} (pre-existing dirty file without backup)")
            continue

        if is_git and _in_git_head(cwd, rel):
            _git(cwd, "--literal-pathspecs", "reset", "HEAD", "--", rel)
            r = _git(cwd, "--literal-pathspecs", "checkout", "HEAD", "--", rel)
            if r.returncode == 0:
                restored.append(rel)
            else:
                skipped.append(f"{rel} (git checkout failed)")
            continue
        # Newly created untracked file (possibly staged, e.g. the target of `git mv`)
        if target.is_file() or target.is_symlink():
            if is_git and _git(cwd, "--literal-pathspecs", "ls-files", "--error-unmatch", "--", rel).returncode == 0:
                _git(cwd, "--literal-pathspecs", "reset", "-q", "HEAD", "--", rel)
            try:
                target.unlink()
            except OSError as exc:
                skipped.append(f"{rel} ({exc})")
                continue
            deleted.append(rel)
        elif not target.exists():
            restored.append(rel)
        else:
            skipped.append(f"{rel} (not a regular file)")

    return {"restored": restored, "deleted": deleted, "skipped": skipped}
