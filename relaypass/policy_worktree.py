"""Git worktree lifecycle, patch export, pre-dirty backup, and surgical revert."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable

from .core import RelayError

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
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *_git_lock_args(args), *args], capture_output=True, timeout=30, input=input
        )
    except subprocess.TimeoutExpired as exc:
        raise RelayError("git_timeout", f"git {' '.join(args)} timed out after 30s") from exc


def _norm_rel(path: str) -> str:
    s = path.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def _is_git_repo(cwd: Path) -> bool:
    r = _git(cwd, "rev-parse", "--is-inside-work-tree")
    return r.returncode == 0 and r.stdout.strip().lower() == "true"


def _git_head(cwd: Path) -> str | None:
    r = _git(cwd, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


VALID_WORKTREE_MODES = ("never", "auto", "always")


def _rev_parse_abs(cwd: Path, flag: str) -> Path | None:
    r = _git(cwd, "rev-parse", flag)
    if r.returncode != 0:
        return None
    raw = r.stdout.strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = cwd / path
    try:
        return path.resolve()
    except OSError:
        return path.absolute()


def _detect_default_branch(cwd: Path) -> str | None:
    r = _git(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if r.returncode == 0:
        ref = r.stdout.strip()
        if ref:
            return ref[len("origin/"):] if ref.startswith("origin/") else ref
    for candidate in ("main", "master"):
        rr = _git(cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{candidate}")
        if rr.returncode == 0 and rr.stdout.strip():
            return candidate
    return None


def detect_git_worktree_context(cwd: Path) -> dict[str, Any]:
    """Pure read-only probe of current git branch/worktree topology for isolation decisions."""
    if not _is_git_repo(cwd):
        return {
            "is_git_repo": False,
            "branch": None,
            "default_branch": None,
            "is_default_branch": False,
            "is_linked_worktree": False,
        }
    branch_r = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    branch = branch_r.stdout.strip() if branch_r.returncode == 0 else None
    if branch == "HEAD":
        branch = None
    default_branch = _detect_default_branch(cwd)
    git_dir = _rev_parse_abs(cwd, "--git-dir")
    common_dir = _rev_parse_abs(cwd, "--git-common-dir")
    return {
        "is_git_repo": True,
        "branch": branch,
        "default_branch": default_branch,
        "is_default_branch": bool(branch and default_branch and branch == default_branch),
        "is_linked_worktree": bool(git_dir is not None and common_dir is not None and git_dir != common_dir),
    }


def resolve_worktree_decision(
    cwd: Path,
    *,
    use_worktree: bool = False,
    worktree_mode: str | None = None,
    protect_default_branch: bool = False,
    has_peer_writer: bool = False,
    role: str = "worker",
) -> tuple[bool, str | None]:
    """Decide whether to isolate a worker in a fresh git worktree; returns (create, reason)."""
    if worktree_mode is not None and worktree_mode not in VALID_WORKTREE_MODES:
        raise RelayError(
            "invalid_args",
            f"worktree_mode must be one of {', '.join(VALID_WORKTREE_MODES)} (got {worktree_mode!r})",
        )
    if role != "worker":
        return (False, None)
    if use_worktree and worktree_mode == "never":
        raise RelayError("conflicting_args", "--worktree conflicts with --worktree-mode never")
    mode = worktree_mode if worktree_mode is not None else ("always" if use_worktree else "never")
    if mode == "always":
        return (True, "explicit")
    if mode == "auto":
        ctx = detect_git_worktree_context(cwd)
        if not ctx["is_git_repo"]:
            return (False, None)
        if has_peer_writer:
            return (True, "auto_peer_conflict")
        if ctx["is_default_branch"]:
            return (True, "auto_default_branch")
        return (False, None)
    if protect_default_branch:
        ctx = detect_git_worktree_context(cwd)
        if ctx["is_default_branch"]:
            raise RelayError(
                "default_branch_protected",
                f"Refusing to edit directly on default branch '{ctx['branch']}'; "
                "pass --worktree / --worktree-mode auto or switch to a task branch/worktree.",
            )
    return (False, None)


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


def _empty_tree_hash(
    cwd: Path, *, git_raw: Callable[..., subprocess.CompletedProcess[bytes]] = _git_raw
) -> str | None:
    r = git_raw(cwd, "hash-object", "-t", "tree", "--stdin", input=b"")
    return r.stdout.decode("ascii", errors="replace").strip() if r.returncode == 0 else None


def export_worktree_patch(
    cwd: Path,
    touched_files: list[str],
    patch_path: Path,
    *,
    base_head: str | None = None,
    git_raw: Callable[..., subprocess.CompletedProcess[bytes]] = _git_raw,
) -> str | None:
    """Write a complete, untruncated, `git apply`-valid patch covering tracked and new untracked touched files."""
    if not touched_files or not _is_git_repo(cwd):
        return None
    touched = sorted({_norm_rel(p) for p in touched_files if _norm_rel(p)})
    if not touched:
        return None
    parts: list[bytes] = []
    # Without HEAD, diff against the empty tree so staged files are not silently omitted.
    base = base_head or _git_head(cwd) or _empty_tree_hash(cwd, git_raw=git_raw)
    tracked_args = ("diff", "--binary", "--no-color") + ((base,) if base else ()) + ("--", *touched)
    r = git_raw(cwd, "--literal-pathspecs", *tracked_args)
    if r.returncode != 0:
        error = r.stderr.decode("utf-8", errors="replace").strip()
        raise RelayError("worktree_patch_failed", f"git tracked diff failed: {error}")
    if r.stdout.strip():
        parts.append(r.stdout)
    r_un = git_raw(cwd, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", *touched)
    if r_un.returncode != 0:
        error = r_un.stderr.decode("utf-8", errors="replace").strip()
        raise RelayError("worktree_patch_failed", f"git untracked-file listing failed: {error}")
    for raw_rel in [x for x in r_un.stdout.split(b"\0") if x]:
        rel = raw_rel.decode("utf-8", errors="replace")
        if not (cwd / rel).is_file():
            continue
        # git diff --no-index exits 1 when differences exist, which is expected here.
        r_new = git_raw(cwd, "--literal-pathspecs", "diff", "--no-index", "--binary", "--no-color", "--", "/dev/null", rel)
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


def backup_pre_dirty_files(
    cwd: Path, snapshot: Any, backup_dir: Path, *, max_bytes: int = 2 * 1024 * 1024
) -> dict[str, Any]:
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


def _read_backup_manifest(backup_dir: Path | None) -> dict[str, Any]:
    backup_manifest: dict[str, Any] = {}
    if backup_dir and (backup_dir / "manifest.json").is_file():
        try:
            backup_manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            backup_manifest = {}
    return backup_manifest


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
    backup_manifest = _read_backup_manifest(backup_dir)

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
