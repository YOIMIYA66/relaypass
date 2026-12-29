"""Bounded, secret-redacted, read-only repository context inspection for MCP callers.

These helpers let a remote MCP client understand an authorized project without granting
a full-privilege filesystem or shell server: every path is confined to an explicit root,
every result is UTF-8 byte-capped, and secret material is redacted before it leaves.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .core import RelayError
from .policy_content import _SECRET_RULES
from .policy_verify import _git, _is_git_repo
from .validate import _is_link_or_junction

MAX_OUTPUT_BYTES = 256_000
MAX_READ_FILE_BYTES = 4_000_000
DEFAULT_OUTPUT_BYTES = 32_000
MAX_STATUS_ENTRIES = 1000
DEFAULT_STATUS_ENTRIES = 200
_BINARY_PROBE_BYTES = 8192
_UNMERGED_STATUSES = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})
_FULL_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def redact_secrets(text: str) -> tuple[str, int, list[str]]:
    """Replace every secret span with a ``[REDACTED:<rule>]`` marker.

    Returns the redacted text, the total number of replacements, and the sorted unique
    rule names that matched. Raw secret values are never returned in metadata.
    """
    count = 0
    names: set[str] = set()

    for name, pattern in _SECRET_RULES:

        def _replace(_match: Any, rule: str = name) -> str:
            nonlocal count
            count += 1
            names.add(rule)
            return f"[REDACTED:{rule}]"

        text = pattern.sub(_replace, text)
    return text, count, sorted(names)


def _validate_cap(name: str, value: int, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise RelayError("invalid_args", f"{name} must be an integer between 1 and {maximum}")
    return value


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool, int]:
    """Cap UTF-8 output at ``max_bytes`` without splitting a multi-byte character."""
    data = text.encode("utf-8")
    total_bytes = len(data)
    if total_bytes <= max_bytes:
        return text, False, total_bytes
    bounded = data[:max_bytes].decode("utf-8", errors="ignore")
    return bounded, True, total_bytes


def _require_dir(cwd: Path) -> Path:
    try:
        root = Path(cwd).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise RelayError("invalid_args", f"cwd does not exist: {cwd}") from exc
    if not root.is_dir():
        raise RelayError("invalid_args", f"cwd is not a directory: {cwd}")
    return root


def _require_git_repo(cwd: Path) -> Path:
    root = _require_dir(cwd)
    if not _is_git_repo(root):
        raise RelayError("not_a_git_repo", f"Not a git repository: {root}")
    return root


def _inside_relative(root: Path, raw: str) -> tuple[str, Path]:
    """Resolve ``raw`` strictly inside ``root`` and return its POSIX relative form.

    Rejects traversal, absolute escapes, and any symlink/junction component under the
    root so a caller cannot pivot outside the authorized workspace.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise RelayError("invalid_args", "path must be a non-empty string")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    lexical = Path(os.path.normpath(str(candidate)))
    try:
        parts = lexical.relative_to(root).parts
    except ValueError as exc:
        raise RelayError("unsafe_path", f"Path escapes cwd: {raw}") from exc
    current = root
    for part in parts:
        current = current / part
        if _is_link_or_junction(current):
            raise RelayError("unsafe_path", f"Path crosses a link or junction: {raw}")
    resolved = lexical.resolve()
    if resolved == root:
        raise RelayError("invalid_args", f"Path must name an entry inside cwd: {raw}")
    if not resolved.is_relative_to(root):
        raise RelayError("unsafe_path", f"Path escapes cwd: {raw}")
    return resolved.relative_to(root).as_posix(), resolved


def _current_branch(cwd: Path) -> str | None:
    result = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    fallback = _git(cwd, "symbolic-ref", "--short", "HEAD")
    return fallback.stdout.strip() if fallback.returncode == 0 and fallback.stdout.strip() else None


def _short_head(cwd: Path) -> str | None:
    result = _git(cwd, "rev-parse", "--short", "HEAD")
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None


def _status_records(cwd: Path) -> list[tuple[str, str, str | None]]:
    """Parse ``git status --porcelain=v1 -z`` into ``(XY, path, original)`` records.

    The NUL-delimited form keeps filenames with spaces or non-ASCII characters intact;
    rename/copy records carry the original path in the following NUL token.
    """
    result = _git(cwd, "status", "--porcelain=v1", "-z")
    if result.returncode != 0:
        raise RelayError("git_status_failed", f"git status failed: {result.stderr.strip()}")
    tokens = result.stdout.split("\0")
    records: list[tuple[str, str, str | None]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if len(token) < 3:
            continue
        xy, path = token[:2], token[3:]
        original = None
        if any(ch in "RC" for ch in xy) and index < len(tokens):
            original = tokens[index]
            index += 1
        records.append((xy, path.replace("\\", "/"), original))
    return records


def repo_status(cwd: Path, *, max_entries: int = DEFAULT_STATUS_ENTRIES) -> dict[str, Any]:
    """Summarize branch, HEAD, and porcelain working-tree state for a git repository."""
    _validate_cap("max_entries", max_entries, MAX_STATUS_ENTRIES)
    root = _require_git_repo(cwd)
    records = _status_records(root)
    total_entries = len(records)
    staged: list[dict[str, Any]] = []
    unstaged: list[dict[str, Any]] = []
    untracked: list[dict[str, Any]] = []
    conflicted: list[dict[str, Any]] = []

    returned = 0
    for xy, path, original in records:
        if returned >= max_entries:
            break
        entry: dict[str, Any] = {"path": path, "status": xy}
        if original is not None:
            entry["from"] = original.replace("\\", "/")
        if xy in _UNMERGED_STATUSES:
            conflicted.append(entry)
        elif xy == "??":
            untracked.append(entry)
        else:
            if xy[0] not in (" ", "?"):
                staged.append(entry)
            if xy[1] not in (" ", "?"):
                unstaged.append(entry)
        returned += 1

    return {
        "cwd": str(root),
        "branch": _current_branch(root),
        "head": _short_head(root),
        "clean": total_entries == 0,
        "total_entries": total_entries,
        "truncated": total_entries > max_entries,
        "staged": staged,
        "unstaged": unstaged,
        "untracked": untracked,
        "conflicted": conflicted,
    }


def _validate_git_ref(ref: str, label: str = "base_ref") -> None:
    if not isinstance(ref, str) or not ref.strip():
        raise RelayError("invalid_args", f"{label} must be a non-empty string")
    if ref.startswith("-"):
        raise RelayError("invalid_args", f"{label} must not start with '-'")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in ref):
        raise RelayError("invalid_args", f"{label} must not contain whitespace or control characters")


def resolve_head(cwd: Path) -> str | None:
    root = _require_git_repo(cwd)
    result = _git(root, "rev-parse", "HEAD")
    sha = result.stdout.strip()
    return sha if result.returncode == 0 and sha else None


def _resolve_commit(root: Path, ref: str, label: str) -> str:
    if ref.startswith("^"):
        raise RelayError("git_diff_failed", f"Invalid git commit ref for {label}: {ref}")
    result = _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    lines = result.stdout.splitlines()
    if result.returncode != 0 or len(lines) != 1 or not _FULL_OID_RE.fullmatch(lines[0]):
        raise RelayError("git_diff_failed", f"Invalid git commit ref for {label}: {ref}")
    oid = lines[0]
    obj_type = _git(root, "cat-file", "-t", oid)
    if obj_type.returncode != 0 or obj_type.stdout.strip() != "commit":
        raise RelayError("git_diff_failed", f"Invalid git commit ref for {label}: {ref}")
    return oid


def _safe_paths(root: Path, paths: list[str]) -> list[str]:
    if not isinstance(paths, list):
        raise RelayError("invalid_args", "paths must be a list of repository-relative strings")
    safe: list[str] = []
    for raw in paths:
        rel, _ = _inside_relative(root, raw)
        safe.append(rel)
    return list(dict.fromkeys(safe))


def repo_diff(
    cwd: Path,
    *,
    paths: list[str] | None = None,
    staged: bool = False,
    base_ref: str | None = None,
    head_ref: str | None = None,
    max_bytes: int = DEFAULT_OUTPUT_BYTES,
    redact: bool = True,
) -> dict[str, Any]:
    """Return a byte-capped, optionally redacted git diff confined to ``cwd``."""
    _validate_cap("max_bytes", max_bytes, MAX_OUTPUT_BYTES)
    if base_ref is not None:
        _validate_git_ref(base_ref)
    if head_ref is not None:
        _validate_git_ref(head_ref, "head_ref")
        if base_ref is None:
            raise RelayError("invalid_args", "head_ref requires base_ref")
        if staged:
            raise RelayError("invalid_args", "head_ref cannot be combined with staged=True")
        if ".." in base_ref or ".." in head_ref:
            raise RelayError("invalid_args", "head_ref cannot be combined with range syntax ('..')")
    elif staged and base_ref is not None and ".." in base_ref:
        raise RelayError("invalid_args", "staged=True cannot be combined with range syntax ('..')")
    root = _require_git_repo(cwd)
    safe_paths = _safe_paths(root, paths) if paths is not None else []

    args = ["diff", "--no-ext-diff", "--no-textconv"]
    if staged:
        args.append("--cached")
    if head_ref is not None:
        if base_ref is None:
            raise RelayError("invalid_args", "head_ref requires base_ref")
        resolved_base = _resolve_commit(root, base_ref, "base_ref")
        resolved_head = _resolve_commit(root, head_ref, "head_ref")
        args.extend([resolved_base, resolved_head, "--"])
    elif base_ref:
        args.extend([base_ref, "--"])
    else:
        args.append("--")
    if safe_paths:
        args.extend(safe_paths)
    result = _git(root, "--literal-pathspecs", *args)
    if result.returncode != 0:
        raise RelayError("git_diff_failed", f"git diff failed: {result.stderr.strip()}")

    text = result.stdout
    redacted_count = 0
    redacted_rules: list[str] = []
    if redact:
        text, redacted_count, redacted_rules = redact_secrets(text)
    bounded, truncated, total_bytes = _truncate_utf8(text, max_bytes)
    return {
        "cwd": str(root),
        "staged": staged,
        "base_ref": base_ref,
        "head_ref": head_ref,
        "paths": safe_paths,
        "diff": bounded,
        "total_bytes": total_bytes,
        "truncated": truncated,
        "redacted_count": redacted_count,
        "redacted_rules": redacted_rules,
    }


def repo_read(
    cwd: Path,
    *,
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
    max_bytes: int = DEFAULT_OUTPUT_BYTES,
    redact: bool = True,
) -> dict[str, Any]:
    """Read a line slice of one UTF-8 text file inside an authorized directory."""
    _validate_cap("max_bytes", max_bytes, MAX_OUTPUT_BYTES)
    if type(start_line) is not int or start_line < 1:
        raise RelayError("invalid_args", "start_line must be an integer greater than zero")
    if end_line is not None and (type(end_line) is not int or end_line < start_line):
        raise RelayError("invalid_args", "end_line must be an integer greater than or equal to start_line")
    root = _require_dir(cwd)
    rel, target = _inside_relative(root, path)
    if not target.is_file():
        raise RelayError("file_not_found", f"File not found: {rel}")
    try:
        if target.stat().st_size > MAX_READ_FILE_BYTES:
            raise RelayError(
                "file_too_large",
                f"File exceeds {MAX_READ_FILE_BYTES} bytes limit: {rel}",
            )
        with target.open("rb") as stream:
            data = stream.read(MAX_READ_FILE_BYTES + 1)
        if len(data) > MAX_READ_FILE_BYTES:
            raise RelayError(
                "file_too_large",
                f"File exceeds {MAX_READ_FILE_BYTES} bytes limit: {rel}",
            )
    except OSError as exc:
        raise RelayError("file_not_found", f"File is not readable: {rel}: {exc}") from exc
    if b"\x00" in data[:_BINARY_PROBE_BYTES]:
        raise RelayError("binary_file", f"Refusing to read binary file: {rel}")

    lines = data.decode("utf-8", errors="replace").splitlines()
    total_lines = len(lines)
    end = total_lines if end_line is None else min(end_line, total_lines)
    selected = lines[start_line - 1 : end] if end >= start_line else []
    content = "\n".join(selected)
    redacted_count = 0
    redacted_rules: list[str] = []
    if redact:
        content, redacted_count, redacted_rules = redact_secrets(content)
    bounded, truncated, total_bytes = _truncate_utf8(content, max_bytes)
    return {
        "cwd": str(root),
        "path": rel,
        "start_line": start_line,
        "end_line": end,
        "total_lines": total_lines,
        "content": bounded,
        "total_bytes": total_bytes,
        "truncated": truncated,
        "redacted_count": redacted_count,
        "redacted_rules": redacted_rules,
    }
