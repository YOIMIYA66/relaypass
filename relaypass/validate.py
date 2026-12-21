"""Unified JSON Schema and semantic preflight validation for config, flow, and job files."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

from .adapters import list_backends
from .core import RelayError
from .flow_spec import FlowSpec, load_flow_spec
from .schemas import SCHEMA_TARGETS, get_schema, validate_against_schema

TARGETS = ("auto", "config", "flow", "job")
_CONFIG_FILENAMES = frozenset({".relaypass.toml", "relaypass.toml"})
_PLUGIN_BACKEND_HINT = "is not a built-in backend; it must be provided by an adapter plugin"


def infer_target(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return "job"
    if path.name.lower() in _CONFIG_FILENAMES:
        return "config"
    if suffix == ".toml":
        return "flow"
    raise RelayError(
        "invalid_args",
        f"Cannot infer a validation target for {path}; pass an explicit target (config, flow, or job)",
    )


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction is not None and is_junction())


def _read_regular_file(path: Path) -> tuple[Path, str]:
    absolute = path.absolute()
    linked = [str(candidate) for candidate in (absolute, *absolute.parents) if _is_link_or_junction(candidate)]
    if linked:
        raise RelayError("unsafe_path", f"Refusing to read through linked path(s): {', '.join(linked)}")
    if not absolute.is_file():
        raise RelayError("file_not_found", f"File not found: {path}")
    try:
        text = absolute.read_text(encoding="utf-8")
    except UnicodeError as exc:
        raise RelayError("invalid_args", f"File is not valid UTF-8: {path}: {exc}") from exc
    return absolute.resolve(), text


def _resolve_target(path: Path, target: str) -> str:
    normalized = target.strip().lower()
    if normalized == "auto":
        return infer_target(path)
    if normalized not in SCHEMA_TARGETS:
        raise RelayError(
            "invalid_args",
            f"Unknown validation target {target!r}; expected one of {', '.join(TARGETS)}",
        )
    return normalized


def _parse(text: str, target: str) -> tuple[Any, str | None]:
    try:
        data = tomllib.loads(text) if target in ("config", "flow") else json.loads(text)
    except (tomllib.TOMLDecodeError, json.JSONDecodeError) as exc:
        return None, f"Invalid {'TOML' if target != 'job' else 'JSON'} syntax: {exc}"
    if not isinstance(data, dict):
        return None, f"Invalid {target} file: the root must be an object or table, not {type(data).__name__}"
    return data, None


def _flow_warnings(spec: FlowSpec, known_backends: set[str]) -> list[str]:
    warnings: list[str] = []
    for name, agent in spec.agents.items():
        label = f"agents.{name}"
        if agent.backend.strip().lower() not in known_backends:
            warnings.append(f"{label}.backend {agent.backend!r} {_PLUGIN_BACKEND_HINT}")
        if agent.worktree and agent.role == "readonly":
            warnings.append(f"{label}: worktree = true has no effect because the agent role is readonly")
        if agent.enforce_verify and not agent.verify_cmds:
            warnings.append(f"{label}: enforce_verify = true without verify_cmds does nothing")
    for step in spec.steps:
        if step.kind == "cycle" and step.reviewer is None and not step.reviewers:
            warnings.append(
                f"steps.{step.id}: cycle step declares no reviewer, so the worker model reviews its own output"
            )
    return warnings


def _config_warnings(data: dict[str, Any], known_backends: set[str]) -> list[str]:
    sections = [("defaults", data.get("defaults"))]
    profiles = data.get("profiles")
    if isinstance(profiles, dict):
        sections.extend((f"profiles.{name}", value) for name, value in profiles.items())
    warnings: list[str] = []
    for label, section in sections:
        if not isinstance(section, dict):
            continue
        for key in ("backend", "reviewer_backend"):
            value = section.get(key)
            if isinstance(value, str) and value.strip().lower() not in known_backends:
                warnings.append(f"[{label}].{key} {value!r} {_PLUGIN_BACKEND_HINT}")
        if section.get("worktree") is True and section.get("role") == "readonly":
            warnings.append(f"[{label}]: worktree = true has no effect because the profile role is readonly")
    return warnings


def _job_warnings(data: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    rounds = data.get("rounds")
    rounds_count = data.get("rounds_count")
    if isinstance(rounds, list) and isinstance(rounds_count, int) and not isinstance(rounds_count, bool):
        if rounds_count != len(rounds):
            warnings.append(
                f"rounds_count is {rounds_count} but the job records {len(rounds)} rounds"
            )
    if data.get("state") == "accepted" and rounds == []:
        warnings.append("state is 'accepted' but the job records no rounds")
    return warnings


def _flow_semantic(path: Path, known_backends: set[str]) -> tuple[list[str], list[str]]:
    try:
        spec = load_flow_spec(path)
    except RelayError as exc:
        if exc.code != "flow_spec_invalid":
            raise
        return [exc.message], []
    return [], _flow_warnings(spec, known_backends)


def validate_file(path: Path, *, target: str = "auto", strict: bool = False) -> dict[str, Any]:
    """Validate a config, flow, or job file against its schema plus semantic advisory rules."""
    file_path = Path(path)
    resolved_target = _resolve_target(file_path, target)
    resolved_path, text = _read_regular_file(file_path)
    data, parse_error = _parse(text, resolved_target)
    schema_errors = validate_against_schema(data, get_schema(resolved_target)) if data is not None else []
    semantic_errors = [parse_error] if parse_error else []
    warnings: list[str] = []
    known_backends = set(list_backends(include_fake=True))
    if data is not None:
        if resolved_target == "flow":
            semantic, warnings = _flow_semantic(resolved_path, known_backends)
            semantic_errors.extend(semantic)
        elif resolved_target == "config":
            warnings = _config_warnings(data, known_backends)
        else:
            warnings = _job_warnings(data)
    valid = not schema_errors and not semantic_errors and not (strict and warnings)
    return {
        "valid": valid,
        "target": resolved_target,
        "path": str(resolved_path),
        "strict": bool(strict),
        "schema_errors": schema_errors,
        "semantic_errors": semantic_errors,
        "warnings": warnings,
        "summary": {
            "schema_error_count": len(schema_errors),
            "semantic_error_count": len(semantic_errors),
            "warning_count": len(warnings),
        },
    }


def render_validation_text(report: dict[str, Any]) -> str:
    summary = report["summary"]
    status = "VALID" if report["valid"] else "INVALID"
    counts = (
        f"schema errors: {summary['schema_error_count']}, "
        f"semantic errors: {summary['semantic_error_count']}, "
        f"warnings: {summary['warning_count']}"
    )
    suffix = ", strict" if report["strict"] else ""
    lines = [f"{status} {report['target']}: {report['path']}", f"  {counts}{suffix}"]
    for title, key in (
        ("schema errors", "schema_errors"),
        ("semantic errors", "semantic_errors"),
        ("warnings", "warnings"),
    ):
        if report[key]:
            lines.append(f"  {title}:")
            lines.extend(f"    - {item}" for item in report[key])
    return "\n".join(lines) + "\n"
