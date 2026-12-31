"""Fail-closed Git target and path-scoped zero-diff verification for Hub decision writeback."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from .core import RelayError
from .mcp_repo_tools import (
    _require_dir,
    _require_git_repo,
    _resolve_commit,
    _safe_paths,
    _validate_git_ref,
    resolve_head,
)
from .policy_verify import _git

_MAX_MISMATCH_PATHS = 50


def resolve_commit_oid(cwd: Path, ref: str, label: str = "review_target") -> str:
    """Resolve `ref` inside git repository `cwd` to a verified full commit OID."""
    _validate_git_ref(ref, label)
    root = _require_git_repo(cwd)
    return _resolve_commit(root, ref, label)


def validate_repo_scope_paths(cwd: Path, paths: list[str]) -> list[str]:
    """Validate and canonicalize repository-relative scope paths under `cwd`."""
    root = _require_dir(cwd)
    return _safe_paths(root, paths)


def _try_resolve_commit(root: Path, ref: str | None) -> str | None:
    if not ref:
        return None
    try:
        _validate_git_ref(ref, "ref")
        return _resolve_commit(root, ref, "ref")
    except RelayError:
        return None


def _is_ancestor(root: Path, ancestor_oid: str, descendant_oid: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", ancestor_oid, descendant_oid).returncode == 0


def _nul_paths(stdout: str) -> list[str]:
    return [entry for entry in stdout.split("\0") if entry]


def _changed_paths_between(
    root: Path, base_oid: str, head_oid: str, scope_paths: list[str] | None = None
) -> list[str]:
    args = [
        "--literal-pathspecs", "diff", "--name-only", "-z", "--no-renames",
        "--no-ext-diff", "--no-textconv", "--ignore-submodules=none",
        base_oid, head_oid, "--",
    ]
    if scope_paths:
        args.extend(scope_paths)
    result = _git(root, *args)
    if result.returncode != 0:
        raise RelayError("git_diff_failed", f"git diff failed: {result.stderr.strip()}")
    return _nul_paths(result.stdout)


def _dirty_scope_paths(root: Path, head_oid: str, scope_paths: list[str]) -> list[str]:
    dirty: list[str] = []
    for extra in (("--cached",), ()):
        result = _git(
            root, "--literal-pathspecs", "diff", *extra, "--name-only", "-z",
            "--no-renames", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none",
            head_oid, "--", *scope_paths,
        )
        if result.returncode != 0:
            raise RelayError("git_diff_failed", f"git diff failed: {result.stderr.strip()}")
        dirty.extend(_nul_paths(result.stdout))
    untracked = _git(
        root, "--literal-pathspecs", "ls-files", "--others", "--exclude-standard",
        "-z", "--", *scope_paths,
    )
    if untracked.returncode != 0:
        raise RelayError("git_diff_failed", f"git ls-files failed: {untracked.stderr.strip()}")
    dirty.extend(_nul_paths(untracked.stdout))
    return sorted(set(dirty))


def _path_matched(scope_path: str, entries: list[str]) -> bool:
    prefix = scope_path + "/"
    return any(entry == scope_path or entry.startswith(prefix) for entry in entries)


def _ensure_tracked_scope_paths(
    root: Path, target_oid: str, actual_head: str, scope_paths: list[str]
) -> None:
    found: list[str] = []
    for oid in (target_oid, actual_head):
        res = _git(root, "--literal-pathspecs", "ls-tree", "--name-only", "-z", oid, "--", *scope_paths)
        if res.returncode != 0:
            raise RelayError("git_diff_failed", f"git ls-tree failed: {res.stderr.strip()}")
        found.extend(_nul_paths(res.stdout))
    remaining = [path for path in scope_paths if not _path_matched(path, found)]
    if remaining:
        diff_res = _git(
            root, "--literal-pathspecs", "diff-tree", "--no-commit-id", "--name-only",
            "-r", "--root", "-m", "-z", target_oid, "--", *remaining,
        )
        if diff_res.returncode != 0:
            raise RelayError("git_diff_failed", f"git diff-tree failed: {diff_res.stderr.strip()}")
        deleted_entries = _nul_paths(diff_res.stdout)
        missing = [path for path in remaining if not _path_matched(path, deleted_entries)]
        if missing:
            raise RelayError(
                "invalid_args",
                f"scope_paths entry not tracked in review_target or HEAD: {missing[0]}",
                details={"missing_scope_paths": missing},
            )


def _resolve_effective_scope(
    root: Path, ticket_scope_paths: list[str] | None, scope_paths: list[str] | None
) -> list[str]:
    ticket_scope = _safe_paths(root, ticket_scope_paths) if ticket_scope_paths else []
    arg_scope = _safe_paths(root, scope_paths) if scope_paths else []
    if not (ticket_scope and arg_scope):
        return arg_scope or ticket_scope
    missing = [
        req for req in ticket_scope
        if not any(req == item or req.startswith(item + "/") for item in arg_scope)
    ]
    if missing:
        raise RelayError(
            "scope_mismatch",
            f"scope_paths omits ticket-pinned path(s): {', '.join(missing)}",
            details={"ticket_scope_paths": ticket_scope, "missing_scope_paths": missing},
        )
    return arg_scope


def _mismatch_details(
    root: Path,
    *,
    expected_head: str | None,
    review_target: str | None,
    actual_head: str | None,
    probe_oid: str | None = None,
    scope_paths: list[str] | None = None,
    drifted_scope_paths: list[str] | None = None,
    dirty_scope_paths: list[str] | None = None,
) -> dict[str, Any]:
    oid = probe_oid or _try_resolve_commit(root, review_target or expected_head)
    is_anc = _is_ancestor(root, oid, actual_head) if oid and actual_head else None
    changed: list[str] = []
    truncated = False
    if is_anc and oid and actual_head and oid != actual_head:
        try:
            all_changed = _changed_paths_between(root, oid, actual_head)
        except RelayError:
            all_changed = []
        truncated = len(all_changed) > _MAX_MISMATCH_PATHS
        changed = all_changed[:_MAX_MISMATCH_PATHS]
    details: dict[str, Any] = {
        "expected_head": expected_head,
        "review_target": review_target,
        "actual_head": actual_head,
        "is_ancestor": is_anc,
        "changed_paths": changed,
        "changed_paths_truncated": truncated,
    }
    if scope_paths:
        details["scope_paths"] = list(scope_paths)
    if drifted_scope_paths:
        details["drifted_scope_paths"] = list(drifted_scope_paths)
    if dirty_scope_paths:
        details["dirty_scope_paths"] = list(dirty_scope_paths)
    return details


def _verify_scoped_zero_diff(
    root: Path,
    target_oid: str,
    actual_head: str,
    scope_paths: list[str],
    *,
    expected_head: str | None,
    review_target: str | None,
) -> dict[str, Any]:
    if not _is_ancestor(root, target_oid, actual_head):
        raise RelayError(
            "head_mismatch",
            f"HEAD mismatch: review_target {target_oid[:12]} is not an ancestor of HEAD {actual_head[:12]}",
            details=_mismatch_details(
                root, expected_head=expected_head, review_target=review_target,
                actual_head=actual_head, probe_oid=target_oid, scope_paths=scope_paths,
            ),
        )
    _ensure_tracked_scope_paths(root, target_oid, actual_head, scope_paths)
    drifted = _changed_paths_between(root, target_oid, actual_head, scope_paths)
    if drifted:
        raise RelayError(
            "head_mismatch",
            f"Scoped HEAD mismatch: reviewed path(s) changed between {target_oid[:12]} and {actual_head[:12]}",
            details=_mismatch_details(
                root, expected_head=expected_head, review_target=review_target,
                actual_head=actual_head, probe_oid=target_oid,
                scope_paths=scope_paths, drifted_scope_paths=drifted,
            ),
        )
    dirty = _dirty_scope_paths(root, actual_head, scope_paths)
    if dirty:
        raise RelayError(
            "head_mismatch",
            f"Scoped working tree mismatch: reviewed path(s) have uncommitted changes relative to HEAD {actual_head[:12]}",
            details=_mismatch_details(
                root, expected_head=expected_head, review_target=review_target,
                actual_head=actual_head, probe_oid=target_oid,
                scope_paths=scope_paths, dirty_scope_paths=dirty,
            ),
        )
    return {
        "verified_head": actual_head,
        "verified_review_target": target_oid,
        "head_verification_mode": "scoped_zero_diff",
        "verified_scope_paths": list(scope_paths),
    }


def _exact_result(actual_head: str, target_oid: str, scope_paths: list[str]) -> dict[str, Any]:
    return {
        "verified_head": actual_head,
        "verified_review_target": target_oid,
        "head_verification_mode": "exact_head",
        "verified_scope_paths": list(scope_paths),
    }


def _resolve_pinned_target(
    root: Path,
    *,
    expected_head: str | None,
    review_target: str | None,
    ticket_review_target: str | None,
    actual_head: str,
    scope_paths: list[str],
) -> tuple[str | None, str | None]:
    ticket_oid = _try_resolve_commit(root, ticket_review_target) if ticket_review_target else None
    if ticket_review_target and ticket_oid is None:
        raise RelayError(
            "head_mismatch",
            f"HEAD mismatch: pinned review_target {ticket_review_target} not found in repository",
            details=_mismatch_details(
                root, expected_head=expected_head, review_target=ticket_review_target,
                actual_head=actual_head, scope_paths=scope_paths,
            ),
        )
    arg_oid = _try_resolve_commit(root, review_target) if review_target else None
    if review_target and arg_oid is None:
        raise RelayError(
            "head_mismatch",
            f"HEAD mismatch: review_target {review_target} not found in repository",
            details=_mismatch_details(
                root, expected_head=expected_head, review_target=review_target,
                actual_head=actual_head, scope_paths=scope_paths,
            ),
        )
    if ticket_oid and arg_oid and ticket_oid != arg_oid:
        raise RelayError(
            "head_mismatch",
            f"review_target mismatch: ticket pinned {ticket_review_target}, caller supplied {review_target}",
            details=_mismatch_details(
                root, expected_head=expected_head, review_target=review_target,
                actual_head=actual_head, probe_oid=ticket_oid, scope_paths=scope_paths,
            ),
        )
    return arg_oid or ticket_oid, review_target or ticket_review_target


def verify_decision_git_target(
    cwd: Path,
    *,
    expected_head: str | None = None,
    review_target: str | None = None,
    ticket_review_target: str | None = None,
    scope_paths: list[str] | None = None,
    ticket_scope_paths: list[str] | None = None,
    head_resolver: Callable[[Path], str | None] = resolve_head,
) -> dict[str, Any]:
    """Verify live HEAD and optional scoped review_target fail-closed before decision resolution."""
    root = _require_git_repo(cwd)
    effective_scope = _resolve_effective_scope(root, ticket_scope_paths, scope_paths)
    actual_head = head_resolver(root)
    if actual_head is None:
        ref = expected_head or review_target or ticket_review_target or "none"
        raise RelayError(
            "head_mismatch",
            f"HEAD mismatch: expected {ref}, actual none",
            details=_mismatch_details(
                root, expected_head=expected_head,
                review_target=review_target or ticket_review_target,
                actual_head=None, scope_paths=effective_scope,
            ),
        )
    pinned_oid, pinned_label = _resolve_pinned_target(
        root, expected_head=expected_head, review_target=review_target,
        ticket_review_target=ticket_review_target, actual_head=actual_head,
        scope_paths=effective_scope,
    )
    if expected_head is not None and pinned_oid is not None:
        if actual_head.lower().startswith(expected_head.lower()):
            if actual_head == pinned_oid:
                return _exact_result(actual_head, pinned_oid, effective_scope)
            if effective_scope:
                return _verify_scoped_zero_diff(
                    root, pinned_oid, actual_head, effective_scope,
                    expected_head=expected_head, review_target=pinned_label,
                )
            raise RelayError(
                "head_mismatch",
                f"HEAD mismatch: review_target {pinned_label} differs from HEAD {actual_head} without scope_paths",
                details=_mismatch_details(
                    root, expected_head=expected_head, review_target=pinned_label,
                    actual_head=actual_head, probe_oid=pinned_oid,
                ),
            )
        if pinned_oid.lower().startswith(expected_head.lower()) and effective_scope:
            return _verify_scoped_zero_diff(
                root, pinned_oid, actual_head, effective_scope,
                expected_head=expected_head, review_target=pinned_label,
            )
        raise RelayError(
            "head_mismatch",
            f"HEAD mismatch: expected {expected_head}, actual {actual_head}",
            details=_mismatch_details(
                root, expected_head=expected_head, review_target=pinned_label,
                actual_head=actual_head, probe_oid=pinned_oid, scope_paths=effective_scope,
            ),
        )
    if pinned_oid is not None:
        if actual_head == pinned_oid:
            return _exact_result(actual_head, pinned_oid, effective_scope)
        if effective_scope:
            return _verify_scoped_zero_diff(
                root, pinned_oid, actual_head, effective_scope,
                expected_head=None, review_target=pinned_label,
            )
        raise RelayError(
            "head_mismatch",
            f"HEAD mismatch: expected {pinned_label}, actual {actual_head}",
            details=_mismatch_details(
                root, expected_head=None, review_target=pinned_label,
                actual_head=actual_head, probe_oid=pinned_oid,
            ),
        )
    if expected_head is not None:
        if actual_head.lower().startswith(expected_head.lower()):
            return _exact_result(actual_head, actual_head, effective_scope)
        if effective_scope:
            expected_oid = _try_resolve_commit(root, expected_head)
            if expected_oid is not None:
                return _verify_scoped_zero_diff(
                    root, expected_oid, actual_head, effective_scope,
                    expected_head=expected_head, review_target=expected_head,
                )
        raise RelayError(
            "head_mismatch",
            f"HEAD mismatch: expected {expected_head}, actual {actual_head}",
            details=_mismatch_details(
                root, expected_head=expected_head, review_target=None,
                actual_head=actual_head, scope_paths=effective_scope,
            ),
        )
    raise RelayError("invalid_args", "scope_paths requires review_target or expected_head")
