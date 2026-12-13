"""Canonical security-key fingerprinting for shared git config files.

Pure stdlib and subprocess-free: the `HEAD` file is read directly and the config is
parsed with a small git-config-syntax reader (sections, quoted subsections, legacy
`[section.sub]` headers, comments, continuations, duplicate and valueless keys).
Anything unreadable or malformed falls back to a raw byte hash, so failures are
fail-closed rather than fail-open.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

_CORE_KEYS = frozenset({
    "hookspath",
    "excludesfile",
    "fsmonitor",
    "sshcommand",
    "pager",
    "autocrlf",
    "symlinks",
    "filemode",
    "bare",
    "worktree",
    "editor",
    "askpass",
    "gitproxy",
    "attributesfile",
})
_ALWAYS_SECTIONS = frozenset({"include", "includeif", "filter", "diff", "credential", "url", "http", "alias"})
_REMOTE_KEYS = frozenset({"url", "pushurl", "fetch", "proxy"})
_SECTION_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9.-]*")
_QUOTED_SECTION_RE = re.compile(r'([A-Za-z][A-Za-z0-9.-]*)\s+"((?:[^"\\]|\\.)*)"', re.DOTALL)
_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
_BRANCH_REF_PREFIX = "ref: refs/heads/"


def read_current_branch(head_path: Path) -> str | None:
    """Return the checked-out branch from a `HEAD` file, or None when detached/unreadable."""
    try:
        if head_path.is_symlink():
            return None
        raw = head_path.read_text(encoding="utf-8", errors="surrogateescape").strip()
    except OSError:
        return None
    if not raw.startswith(_BRANCH_REF_PREFIX):
        return None
    branch = raw[len(_BRANCH_REF_PREFIX):].strip()
    return branch or None


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _logical_lines(text: str) -> list[str]:
    """Join backslash-continued physical lines (odd trailing backslashes continue)."""
    out: list[str] = []
    buf = ""
    for physical in text.split("\n"):
        line = physical[:-1] if physical.endswith("\r") else physical
        if (len(line) - len(line.rstrip("\\"))) % 2 == 1:
            buf += line[:-1]
            continue
        out.append(buf + line)
        buf = ""
    if buf:
        out.append(buf)
    return out


def _strip_comment(line: str) -> str:
    quoted = False
    i = 0
    while i < len(line):
        char = line[i]
        if char == "\\":
            i += 2
            continue
        if char == '"':
            quoted = not quoted
        elif not quoted and char in "#;":
            return line[:i]
        i += 1
    return line


def _unescape(text: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            out.append(text[i + 1])
            i += 2
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _parse_section(inner: str) -> tuple[str, str]:
    if '"' in inner:
        match = _QUOTED_SECTION_RE.fullmatch(inner)
        if match is None:
            raise ValueError("malformed quoted subsection")
        return match.group(1).lower(), _unescape(match.group(2))
    if "." in inner:
        section, _, subsection = inner.partition(".")
        if not _SECTION_NAME_RE.fullmatch(section) or not subsection:
            raise ValueError("malformed legacy section")
        return section.lower(), subsection
    if not _SECTION_NAME_RE.fullmatch(inner):
        raise ValueError("malformed section name")
    return inner.lower(), ""


def _split_key_value(line: str) -> tuple[str, str | None]:
    quoted = False
    i = 0
    while i < len(line):
        char = line[i]
        if char == "\\":
            i += 2
            continue
        if char == '"':
            quoted = not quoted
        elif char == "=" and not quoted:
            return line[:i].strip(), line[i + 1:].strip()
        i += 1
    return line.strip(), None


def _parse_entries(text: str) -> list[tuple[str, str, str, str]]:
    entries: list[tuple[str, str, str, str]] = []
    section: tuple[str, str] | None = None
    for raw_line in _logical_lines(text):
        line = _strip_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("["):
            if not line.endswith("]"):
                raise ValueError("unterminated section header")
            section = _parse_section(line[1:-1].strip())
            continue
        if section is None:
            raise ValueError("key outside section")
        key, value = _split_key_value(line)
        if not _KEY_RE.fullmatch(key):
            raise ValueError("malformed key")
        entries.append((section[0], section[1], key.lower(), "<true>" if value is None else value))
    return entries


def _is_security_relevant(section: str, subsection: str, key: str, current_branch: str | None) -> bool:
    if section == "core":
        return key in _CORE_KEYS
    if section in _ALWAYS_SECTIONS:
        return True
    if section == "remote":
        return key in _REMOTE_KEYS
    if section == "branch":
        return current_branch is not None and subsection == current_branch
    return False


def _canonical_digest(entries: list[tuple[str, str, str, str]], current_branch: str | None) -> str:
    kept = [
        [section, subsection, key, value]
        for section, subsection, key, value in entries
        if _is_security_relevant(section, subsection, key, current_branch)
    ]
    kept.sort(key=lambda item: (item[0], item[1], item[2]))
    payload = json.dumps(kept, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "sec_v1_" + _sha256_bytes(payload)


def hash_shared_git_config(config_path: Path, *, current_branch: str | None = None) -> str | None:
    """Return a canonical security-key fingerprint of a shared `.git/config`, or None if absent."""
    try:
        if config_path.is_symlink():
            try:
                target = os.readlink(config_path)
            except OSError:
                return None
            return "sec_v1_" + _sha256_bytes(f"symlink:{target}".encode("utf-8", errors="surrogateescape"))
        if not config_path.is_file():
            return None
        raw = config_path.read_bytes()
    except OSError:
        return None
    raw_digest = "sec_v1_raw_" + _sha256_bytes(raw)
    try:
        entries = _parse_entries(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return raw_digest
    return _canonical_digest(entries, current_branch)


def resolve_git_path(cwd: Path, raw: str) -> Path:
    p = Path(raw.strip())
    return p if p.is_absolute() else cwd / p


def join_config_hash(cfg: str | None, wt_cfg: str | None) -> str | None:
    if cfg is None and wt_cfg is None:
        return None
    return f"{cfg or ''}:{wt_cfg or ''}"


def hash_shared_config_lines(cwd: Path, cfg_line: str, head_line: str) -> str | None:
    cfg_path = resolve_git_path(cwd, cfg_line)
    head_path = resolve_git_path(cwd, head_line)
    return hash_shared_git_config(cfg_path, current_branch=read_current_branch(head_path))


def git_config_hash(cwd: Path, *, git_fn: Any, hash_fn: Any, shared_only: bool = False) -> str | None:
    path_args = [arg for git_rel in ("config", "config.worktree", "HEAD") for arg in ("--git-path", git_rel)]
    r = git_fn(cwd, "rev-parse", *path_args)
    lines = r.stdout.splitlines()
    if r.returncode != 0 or len(lines) < 3:
        return None
    cfg = hash_shared_config_lines(cwd, lines[0], lines[2])
    return cfg if shared_only else join_config_hash(cfg, hash_fn(cwd, lines[1]))


def git_repo_meta(cwd: Path, *, git_fn: Any, hash_fn: Any) -> tuple[bool, str | None, str | None]:
    path_args = [arg for git_rel in ("info/exclude", "config", "config.worktree", "HEAD") for arg in ("--git-path", git_rel)]
    r = git_fn(cwd, "rev-parse", "--is-inside-work-tree", *path_args)
    lines = r.stdout.splitlines()
    if r.returncode != 0 or len(lines) < 5 or lines[0].strip().lower() != "true":
        return False, None, None
    return True, hash_fn(cwd, lines[1]), join_config_hash(
        hash_shared_config_lines(cwd, lines[2], lines[4]), hash_fn(cwd, lines[3])
    )
