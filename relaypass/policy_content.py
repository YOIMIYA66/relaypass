"""Mechanical touched-file, diff-size, and added-secret content gates."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .core import RelayError
from .policy_verify import _git as _git, _is_git_repo as _is_git_repo, _norm_rel as _norm_rel

_SECRET_RULES = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("private_key", r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"),
        ("aws_access_key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        ("github_token", r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b"),
        ("slack_token", r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
        ("anthropic_key", r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
        ("openai_key", r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}\b"),
        ("google_api_key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
    )
)
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def validate_content_gate_args(
    *,
    max_files_changed: int | None = None,
    max_diff_lines: int | None = None,
    block_secrets: bool = False,
) -> None:
    for name, value in (("max_files_changed", max_files_changed), ("max_diff_lines", max_diff_lines)):
        if value is not None and (type(value) is not int or value < 1):
            raise RelayError("invalid_args", f"{name} must be an integer greater than zero")


def _paths(touched_files: list[str]) -> list[str]:
    return sorted({_norm_rel(path) for path in touched_files if _norm_rel(path)})


def _text_file(path: Path, *, max_bytes: int | None = None) -> str | None:
    if path.is_symlink():
        return None
    try:
        with path.open("rb") as stream:
            first = stream.read(8192)
            if b"\x00" in first or (max_bytes is not None and len(first) > max_bytes):
                return None
            if max_bytes is not None:
                rest = stream.read(max_bytes - len(first) + 1)
                if len(first) + len(rest) > max_bytes:
                    return None
            else:
                rest = stream.read()
        return (first + rest).decode("utf-8", errors="replace")
    except OSError:
        return None


def _untracked_files(cwd: Path, paths: list[str]) -> list[str]:
    result = _git(
        cwd, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", *paths
    )
    if result.returncode != 0:
        raise RelayError("git_status_failed", f"git untracked-file listing failed: {result.stderr.strip()}")
    return [_norm_rel(path) for path in result.stdout.split("\0") if path]


def _line_findings(rule_path: str, line_number: int, text: str) -> list[dict[str, Any]]:
    return [
        {"rule": name, "path": rule_path, "line": line_number}
        for name, pattern in _SECRET_RULES
        if pattern.search(text)
    ]


def count_diff_lines(cwd: Path, touched_files: list[str], *, base_head: str | None = None) -> int:
    paths = _paths(touched_files)
    if not paths:
        return 0
    if not _is_git_repo(cwd):
        return sum(len(text.splitlines()) for path in paths if (text := _text_file(cwd / path)) is not None)
    args = ("diff", "--numstat", base_head, "--", *paths) if base_head else ("diff", "--numstat", "--", *paths)
    result = _git(cwd, "--literal-pathspecs", *args)
    if result.returncode != 0:
        raise RelayError("git_diff_failed", f"git diff --numstat failed: {result.stderr.strip()}")
    total = 0
    for line in result.stdout.splitlines():
        fields = line.split("\t", 2)
        if len(fields) == 3:
            total += int(fields[0]) if fields[0].isdigit() else 0
            total += int(fields[1]) if fields[1].isdigit() else 0
    for rel in _untracked_files(cwd, paths):
        text = _text_file(cwd / rel)
        if text is not None:
            total += len(text.splitlines())
    return total


_C_ESCAPES = {
    "a": b"\a", "b": b"\b", "f": b"\f", "n": b"\n", "r": b"\r", "t": b"\t", "v": b"\v", "\\": b"\\", '"': b'"',
}


def _unquote_git_path(raw: str) -> str:
    # git quotes non-ASCII paths C-style with octal escapes; those bytes are UTF-8, not JSON \u escapes.
    if len(raw) < 2 or not raw.startswith('"') or not raw.endswith('"'):
        return raw
    out = bytearray()
    i, end = 1, len(raw) - 1
    while i < end:
        ch = raw[i]
        if ch != "\\" or i + 1 >= end:
            out.extend(ch.encode("utf-8"))
            i += 1
        elif raw[i + 1] in _C_ESCAPES:
            out.extend(_C_ESCAPES[raw[i + 1]])
            i += 2
        elif raw[i + 1] in "01234567":
            j = i + 1
            while j < min(i + 4, end) and raw[j] in "01234567":
                j += 1
            out.append(int(raw[i + 1 : j], 8) & 0xFF)
            i = j
        else:
            out.extend(raw[i + 1].encode("utf-8"))
            i += 2
    return out.decode("utf-8", errors="replace")


def _diff_path(header: str) -> str | None:
    raw = _unquote_git_path(header[4:])
    if raw == "/dev/null":
        return None
    if raw.startswith("b/"):
        raw = raw[2:]
    return _norm_rel(raw)


def _tracked_secret_findings(cwd: Path, paths: list[str], base_head: str | None) -> list[dict[str, Any]]:
    args = ("diff", "--unified=0", base_head, "--", *paths) if base_head else ("diff", "--unified=0", "--", *paths)
    result = _git(cwd, "--literal-pathspecs", *args)
    if result.returncode != 0:
        raise RelayError("git_diff_failed", f"git added-line diff failed: {result.stderr.strip()}")
    findings: list[dict[str, Any]] = []
    current_path: str | None = None
    new_line: int | None = None
    in_header = False
    for line in result.stdout.splitlines():
        if line.startswith("diff --git "):
            current_path, new_line, in_header = None, None, True
        elif in_header and line.startswith("+++ "):
            current_path = _diff_path(line)
        elif line.startswith("@@ "):
            # Added body lines may themselves start with "+++ "; only pre-hunk lines are file headers.
            in_header = False
            match = _HUNK_RE.match(line)
            new_line = int(match.group(1)) if match else None
        elif not in_header and line.startswith("+") and current_path is not None and new_line is not None:
            findings.extend(_line_findings(current_path, new_line, line[1:]))
            new_line += 1
    return findings


def scan_added_secrets(
    cwd: Path, touched_files: list[str], *, base_head: str | None = None
) -> list[dict[str, Any]]:
    paths = _paths(touched_files)
    if not paths:
        return []
    is_git = _is_git_repo(cwd)
    findings = _tracked_secret_findings(cwd, paths, base_head) if is_git else []
    new_files = _untracked_files(cwd, paths) if is_git else paths
    for rel in new_files:
        text = _text_file(cwd / rel, max_bytes=512 * 1024)
        if text is not None:
            for line_number, line in enumerate(text.splitlines(), 1):
                findings.extend(_line_findings(rel, line_number, line))
    return sorted(findings, key=lambda finding: (finding["path"], finding["line"], finding["rule"]))


def evaluate_content_gates(
    cwd: Path | None,
    touched_files: list[str],
    *,
    base_head: str | None = None,
    max_files_changed: int | None = None,
    max_diff_lines: int | None = None,
    block_secrets: bool = False,
) -> list[str]:
    validate_content_gate_args(
        max_files_changed=max_files_changed, max_diff_lines=max_diff_lines, block_secrets=block_secrets
    )
    paths = _paths(touched_files)
    if cwd is None or not paths:
        return []
    violations: list[str] = []
    if max_files_changed is not None and len(paths) > max_files_changed:
        violations.append(f"Touched file count {len(paths)} exceeds --max-files-changed {max_files_changed}")
    if max_diff_lines is not None:
        changed = count_diff_lines(cwd, paths, base_head=base_head)
        if changed > max_diff_lines:
            violations.append(f"Changed diff lines {changed} exceeds --max-diff-lines {max_diff_lines}")
    if block_secrets:
        findings = scan_added_secrets(cwd, paths, base_head=base_head)
        for finding in findings[:10]:
            violations.append(
                f"Potential secret detected ({finding['rule']}) in added line: {finding['path']}:{finding['line']}"
            )
        if len(findings) > 10:
            violations.append(f"(+{len(findings) - 10} more)")
    return violations
