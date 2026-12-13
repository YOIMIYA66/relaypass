"""Mechanical safety gate: git delta isolation, allow/deny globs, no-commit, and audit-log integrity."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import subprocess as subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from .core import RelayError
from .policy_content import evaluate_content_gates
from .policy_gitconfig import hash_shared_git_config, read_current_branch
from .policy_verify import (
    VerifyResult as VerifyResult,
    _git as _git,
    _git_head as _git_head,
    _git_raw as _git_raw,
    _is_git_repo as _is_git_repo,
    _norm_rel as _norm_rel,
    committed_files_between as committed_files_between,
    export_worktree_patch as _export_verified_worktree_patch,
    format_verify_failure as format_verify_failure,
    git_diff_excerpt as _git_diff_excerpt,
    run_verify_commands as _run_verify_commands,
)
from .policy_worktree import (
    _empty_tree_hash as _empty_tree_hash, _force_rm_readonly as _force_rm_readonly, _git_index_entries as _git_index_entries, _in_git_head as _in_git_head, _normalize_new_file_header as _normalize_new_file_header, _parent_within_cwd as _parent_within_cwd, _restore_index_entries as _restore_index_entries, _restore_pre_dirty_index as _restore_pre_dirty_index, backup_pre_dirty_files as backup_pre_dirty_files, create_worktree as create_worktree, remove_worktree as remove_worktree, revert_touched_files as revert_touched_files,
)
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


IGNORED_UNTRACKED_CACHE_GLOBS = (
    "__pycache__/*.pyc", "**/__pycache__/*.pyc", "__pycache__/*.pyo", "**/__pycache__/*.pyo",
    "*.pyc", "**/*.pyc", "*.pyo", "**/*.pyo", ".pytest_cache/**", "**/.pytest_cache/**", ".mypy_cache/**",
    "**/.mypy_cache/**", ".ruff_cache/**", "**/.ruff_cache/**",
)


def _status_entry(full: Path, xy: str) -> dict[str, Any]:
    return {"status": xy, "exists": full.exists(), "sha256": _sha256_file(full) if full.is_symlink() or full.is_file() else None}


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


def _git_status_v2_and_head(cwd: Path) -> tuple[str | None, dict[str, dict[str, Any]]]:
    r = _git(cwd, "status", "--porcelain=v2", "--branch", "-uall", "-z")
    if r.returncode != 0:
        raise RelayError("git_status_failed", f"git status failed: {r.stderr.strip()}")
    head: str | None = None
    entries: dict[str, dict[str, Any]] = {}
    tokens = iter(r.stdout.split("\0"))
    for token in tokens:
        if not token:
            continue
        if token.startswith("# branch.oid "):
            oid = token.removeprefix("# branch.oid ").strip()
            head = None if oid == "(initial)" else oid
            continue
        kind = token[0]
        if kind in ("1", "2", "u"):
            fields = token.split(" ", {"1": 8, "2": 9, "u": 10}[kind])
            if len(fields) != {"1": 9, "2": 10, "u": 11}[kind]:
                continue
            xy = fields[1].replace(".", " ")
            rel = fields[-1]
            if kind == "2":
                src_rel = _norm_rel(next(tokens, ""))
                if src_rel and src_rel not in entries:
                    entries[src_rel] = _status_entry(cwd / src_rel, f"{xy}:src")
        elif token.startswith(("? ", "! ")):
            xy = token[0] * 2
            rel = token[2:]
        else:
            continue
        norm = _norm_rel(rel)
        if xy == "??" and matches_any(norm, list(IGNORED_UNTRACKED_CACHE_GLOBS)):
            continue
        if norm:
            entries[norm] = _status_entry(cwd / norm, xy)
    return head, entries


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


def _git_path_full(cwd: Path, raw: str) -> Path:
    p = Path(raw.strip())
    return p if p.is_absolute() else cwd / p


def _hash_git_path(cwd: Path, raw: str) -> str | None:
    return _sha256_file(_git_path_full(cwd, raw))


def _git_path_hash(cwd: Path, git_rel: str) -> str | None:
    r = _git(cwd, "rev-parse", "--git-path", git_rel)
    return _hash_git_path(cwd, r.stdout) if r.returncode == 0 else None


def _join_config_hash(cfg: str | None, wt_cfg: str | None) -> str | None:
    if cfg is None and wt_cfg is None:
        return None
    return f"{cfg or ''}:{wt_cfg or ''}"


def _shared_config_hash(cwd: Path, cfg_line: str, head_line: str) -> str | None:
    cfg_path = _git_path_full(cwd, cfg_line)
    head_path = _git_path_full(cwd, head_line)
    return hash_shared_git_config(cfg_path, current_branch=read_current_branch(head_path))


def _git_config_hash(cwd: Path, *, shared_only: bool = False) -> str | None:
    path_args = [arg for git_rel in ("config", "config.worktree", "HEAD") for arg in ("--git-path", git_rel)]
    r = _git(cwd, "rev-parse", *path_args)
    lines = r.stdout.splitlines()
    if r.returncode != 0 or len(lines) < 3:
        return None
    cfg = _shared_config_hash(cwd, lines[0], lines[2])
    return cfg if shared_only else _join_config_hash(cfg, _hash_git_path(cwd, lines[1]))


def _git_repo_meta(cwd: Path) -> tuple[bool, str | None, str | None]:
    """Batch the work-tree check and path lookups (exclude/config/config.worktree/HEAD) into one rev-parse call."""
    path_args = [
        arg
        for git_rel in ("info/exclude", "config", "config.worktree", "HEAD")
        for arg in ("--git-path", git_rel)
    ]
    r = _git(cwd, "rev-parse", "--is-inside-work-tree", *path_args)
    lines = r.stdout.splitlines()
    if r.returncode != 0 or len(lines) < 5 or lines[0].strip().lower() != "true":
        return False, None, None
    exclude_hash = _hash_git_path(cwd, lines[1])
    cfg = _shared_config_hash(cwd, lines[2], lines[4])
    wt_cfg = _hash_git_path(cwd, lines[3])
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
            cwd=str(data.get("cwd") or ""), is_git=bool(data.get("is_git", False)), head=data.get("head"),
            files=dict(data.get("files") or {}), audit_logs=dict(data.get("audit_logs") or {}),
            index_flags=dict(data.get("index_flags") or {}), exclude_hash=data.get("exclude_hash"),
            config_hash=data.get("config_hash"),
        )


def capture_snapshot(
    cwd: Path, *, audit_logs: list[str] | None = None, deny_globs: list[str] | None = None
) -> WorkspaceSnapshot:
    """Capture workspace git HEAD, dirty/untracked file hashes, and protected audit-log hashes."""
    is_git, exclude_hash, config_hash = _git_repo_meta(cwd)
    head: str | None = None
    files: dict[str, dict[str, Any]] = {}
    index_flags: dict[str, str] = {}
    if is_git:
        calls: list[tuple[Callable[..., Any], tuple[Any, ...]]] = [
            (_git_status_v2_and_head, (cwd,)),
            (_git_index_flags, (cwd,)),
        ]
        if deny_globs:
            calls.append((_git_ignored_deny_files, (cwd, deny_globs)))
        # Results are collected in submission order so git failures surface deterministically.
        with ThreadPoolExecutor(max_workers=4) as pool:
            status_and_head, index_flags, *ignored = [f.result() for f in [pool.submit(fn, *args) for fn, args in calls]]
        head, files = status_and_head
        for rel, flag in index_flags.items():
            if rel not in files:
                files[rel] = _status_entry(cwd / rel, f"idx:{flag}")
        for extra in ignored:
            files.update(extra)
    audits = {norm: _sha256_file(cwd / norm) for norm in map(_norm_rel, audit_logs or [])}
    return WorkspaceSnapshot(
        cwd=str(cwd.resolve()), is_git=is_git, head=head, files=files, audit_logs=audits, index_flags=index_flags, exclude_hash=exclude_hash, config_hash=config_hash,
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
            before_config = before_config.rsplit(":", 1)[0]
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
    cwd: Path | None = None,
    max_files_changed: int | None = None,
    max_diff_lines: int | None = None,
    block_secrets: bool = False,
    content_base_head: str | None = None,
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
        if max_files_changed is not None or max_diff_lines is not None or block_secrets:
            violations.extend(evaluate_content_gates(
                cwd,
                touched,
                base_head=before.head if content_base_head is None else content_base_head,
                max_files_changed=max_files_changed,
                max_diff_lines=max_diff_lines,
                block_secrets=block_secrets,
            ))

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
    return _git_diff_excerpt(
        cwd, touched_files, max_chars=max_chars, base_head=base_head,
        git=_git, git_head=_git_head, is_git_repo=_is_git_repo,
    )


def run_verify_commands(cwd: Path, cmds: list[str], *, timeout: int = 300) -> VerifyResult:
    return _run_verify_commands(
        cwd, cmds, timeout=timeout, job_factory=_WinJobObject, tree_terminator=terminate_tree
    )


def export_worktree_patch(
    cwd: Path, touched_files: list[str], patch_path: Path, *, base_head: str | None = None
) -> str | None:
    return _export_verified_worktree_patch(cwd, touched_files, patch_path, base_head=base_head, git_raw=_git_raw)
