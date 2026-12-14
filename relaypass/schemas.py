"""Pure-stdlib JSON Schema generation, export, and lightweight validation."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from .config import (
    BOOL_KEYS,
    BUILTIN_DEFAULTS,
    INT_KEYS,
    KEY_ALIASES,
    LIST_KEYS,
    STR_KEYS,
    WORKTREE_MODE_KEYS,
)
from .core import RelayError
from .policy_worktree import VALID_WORKTREE_MODES
from .store import JOB_ID_RE

SCHEMA_DRAFT = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_TARGETS = ("config", "flow", "job")
SCHEMA_FILENAMES = {
    "config": "relaypass-config.schema.json",
    "flow": "flow-spec.schema.json",
    "job": "job-record.schema.json",
}
SCHEMA_BASE_URL = "https://yoimiya66.github.io/relaypass/schemas"


def _schema_header(target: str, title: str, description: str) -> dict[str, Any]:
    return {
        "$schema": SCHEMA_DRAFT,
        "$id": f"{SCHEMA_BASE_URL}/{SCHEMA_FILENAMES[target]}",
        "title": title,
        "description": description,
        "type": "object",
    }


def _profile_value_schema(key: str) -> dict[str, Any]:
    schema: dict[str, Any]
    if key in WORKTREE_MODE_KEYS:
        schema = {
            "type": "string",
            "enum": list(VALID_WORKTREE_MODES),
            "description": f"Worktree isolation mode for {key} (never, auto, or always).",
        }
    elif key in BOOL_KEYS:
        schema = {"type": "boolean", "description": f"Boolean value for {key}."}
    elif key in INT_KEYS:
        minimum = 0 if key in ("max_fix_rounds", "max_model_request_retries") else 1
        if key == "max_concurrent":
            description = (
                f"Maximum concurrent delegated jobs (integer >= 1, default {BUILTIN_DEFAULTS[key]}; "
                "overridable via RELAYPASS_MAX_CONCURRENT or --max-concurrent)."
            )
        else:
            description = f"Integer value for {key}."
        schema = {"type": "integer", "minimum": minimum, "description": description}
    elif key in STR_KEYS:
        schema = {"type": "string", "description": f"String value for {key}."}
    elif key in LIST_KEYS:
        schema = {
            "oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}],
            "description": f"String or list of strings for {key}.",
        }
    else:
        raise ValueError(f"Unknown profile key: {key}")
    default = BUILTIN_DEFAULTS.get(key)
    if default is not None:
        schema["default"] = list(default) if isinstance(default, list) else default
    return schema


def build_config_schema() -> dict[str, Any]:
    properties = {
        key: _profile_value_schema(key)
        for key in sorted(BOOL_KEYS | INT_KEYS | STR_KEYS | LIST_KEYS | WORKTREE_MODE_KEYS)
    }
    properties["allow_commit"] = {
        "type": "boolean",
        "default": False,
        "description": "Alias that sets forbid_commit to the inverse of this value.",
    }
    for alias, canonical in sorted(KEY_ALIASES.items()):
        properties[alias] = _profile_value_schema(canonical)
        properties[alias]["description"] = f"Alias for the canonical {canonical} key."
    schema = _schema_header(
        "config",
        "Relaypass configuration",
        "Project-local or global Relaypass profile configuration.",
    )
    schema.update({
        "additionalProperties": False,
        "properties": {
            "defaults": {
                "$ref": "#/$defs/profileSection",
                "description": "Default settings applied before a selected profile.",
            },
            "profiles": {
                "type": "object",
                "additionalProperties": {"$ref": "#/$defs/profileSection"},
                "description": "Named configuration profiles.",
            },
        },
        "$defs": {
            "profileSection": {
                "type": "object",
                "additionalProperties": False,
                "properties": properties,
            }
        },
    })
    return schema


def _flow_agent_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["backend"],
        "additionalProperties": False,
        "properties": {
            "backend": {"type": "string", "minLength": 1},
            "model": {"type": "string"},
            "effort": {"type": "string"},
            "role": {"type": "string", "enum": ["worker", "readonly"], "default": "worker"},
            "allow": {"type": "array", "items": {"type": "string"}, "default": []},
            "deny": {"type": "array", "items": {"type": "string"}, "default": []},
            "audit_logs": {"type": "array", "items": {"type": "string"}, "default": []},
            "verify_cmds": {"type": "array", "items": {"type": "string"}, "default": []},
            "enforce_verify": {"type": "boolean", "default": False},
            "worktree": {"type": "boolean", "default": False},
            "forbid_commit": {"type": "boolean", "default": True},
            "allow_non_git": {"type": "boolean", "default": False},
            "timeout": {"type": "integer", "minimum": 1, "default": 900},
        },
    }


def _step_common(kind: str, required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "required": required,
        "additionalProperties": False,
        "properties": {
            "id": {"type": "string", "pattern": JOB_ID_RE.pattern},
            "kind": {"const": kind},
            "prompt": {"type": "string", "minLength": 1},
            "depends_on": {
                "type": "array",
                "items": {"type": "string", "pattern": JOB_ID_RE.pattern},
                "default": [],
            },
        },
    }


def _flow_step_schemas() -> dict[str, Any]:
    run = _step_common("run", ["id", "kind", "agent", "prompt"])
    run["properties"]["agent"] = {"type": "string", "minLength": 1}
    cycle = _step_common("cycle", ["id", "kind", "agent", "prompt"])
    cycle["properties"].update({
        "agent": {"type": "string", "minLength": 1},
        "reviewer": {"type": "string", "minLength": 1},
        "max_fix_rounds": {"type": "integer", "minimum": 0, "default": 1},
    })
    synthesize = _step_common("synthesize", ["id", "kind", "agents", "synthesizer", "prompt"])
    synthesize["properties"].update({
        "agents": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
        "synthesizer": {"type": "string", "minLength": 1},
    })
    return {"runStep": run, "cycleStep": cycle, "synthesizeStep": synthesize}


def build_flow_schema() -> dict[str, Any]:
    schema = _schema_header(
        "flow",
        "Relaypass flow specification",
        "Declarative Relaypass workflow with agents and directed acyclic graph steps.",
    )
    schema.update({
        "required": ["agents", "steps"],
        "additionalProperties": False,
        "properties": {
            "flow": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "string", "pattern": JOB_ID_RE.pattern, "minLength": 1},
                    "auto_revert_on_gate_fail": {"type": "boolean", "default": False},
                    "quiet": {"type": "boolean", "default": True},
                },
            },
            "agents": {
                "type": "object",
                "minProperties": 1,
                "additionalProperties": {"$ref": "#/$defs/agentSpec"},
            },
            "steps": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/stepSpec"}},
        },
        "$defs": {
            "agentSpec": _flow_agent_schema(),
            "stepSpec": {
                "oneOf": [
                    {"$ref": "#/$defs/runStep"},
                    {"$ref": "#/$defs/cycleStep"},
                    {"$ref": "#/$defs/synthesizeStep"},
                ]
            },
            **_flow_step_schemas(),
        },
    })
    return schema


def _job_round_defs() -> dict[str, Any]:
    return {
        "parsedTurn": {
            "type": "object",
            "additionalProperties": True,
            "properties": {
                "status": {"type": "string"}, "summary": {"type": "string"},
                "question": {"type": "string"}, "reason": {"type": "string"},
                "inferred": {"type": "boolean"},
            },
        },
        "gateResult": {
            "type": "object",
            "additionalProperties": True,
            "properties": {
                "passed": {"type": "boolean"},
                "touched_files": {"type": "array", "items": {"type": "string"}},
                "violations": {"type": "array", "items": {"type": "string"}},
                "head_before": {"type": ["string", "null"]},
                "head_after": {"type": ["string", "null"]},
            },
        },
        "roundRecord": {
            "type": "object",
            "additionalProperties": True,
            "properties": {
                "round_index": {"type": "integer", "minimum": 1},
                "kind": {"type": "string"}, "timestamp": {"type": "string"},
                "backend": {"type": "string"}, "model": {"type": "string"},
                "effort": {"type": ["string", "null"]}, "role": {"type": "string"},
                "native_session_id": {"type": ["string", "null"]},
                "exit_code": {"type": "integer"}, "duration_ms": {"type": "integer", "minimum": 0},
                "credits": {"type": ["number", "null"]}, "cost_usd": {"type": ["number", "null"]},
                "num_turns": {"type": ["integer", "null"]},
                "native_model_keys": {"type": "array", "items": {"type": "string"}},
                "verified_effort": {"type": ["string", "null"]},
                "transcript_path": {"type": ["string", "null"]},
                "warnings": {"type": "array", "items": {"type": "string"}},
                "parsed": {"$ref": "#/$defs/parsedTurn"}, "gate": {"$ref": "#/$defs/gateResult"},
                "prompt_path": {"type": "string"}, "response_path": {"type": "string"},
                "artifacts_dir": {"type": "string"},
            },
        },
    }


def _job_summary_defs() -> dict[str, Any]:
    verify_result = {
        "type": "object",
        "additionalProperties": True,
        "properties": {
            "command": {"type": "string"}, "passed": {"type": "boolean"},
            "exit_code": {"type": "integer"}, "timed_out": {"type": "boolean"},
            "duration_ms": {"type": "integer", "minimum": 0},
            "stdout_tail": {"type": "string"}, "stderr_tail": {"type": "string"},
        },
    }
    model_credits = {
        "type": "object",
        "additionalProperties": True,
        "properties": {
            "rounds": {"type": "integer", "minimum": 0},
            "credits": {"type": "number"}, "cost_usd": {"type": "number"},
            "duration_ms": {"type": "integer", "minimum": 0},
        },
    }
    return {
        "verifyResult": verify_result,
        "verifySummary": {
            "type": "object",
            "additionalProperties": True,
            "properties": {
                "passed": {"type": "boolean"}, "commands_count": {"type": "integer", "minimum": 0},
                "failed_commands": {"type": "array", "items": {"type": "string"}},
                "report_path": {"type": ["string", "null"]},
                "results": {"type": "array", "items": {"$ref": "#/$defs/verifyResult"}},
            },
        },
        "reviewSummary": {
            "type": "object",
            "additionalProperties": True,
            "properties": {
                "round_index": {"type": "integer", "minimum": 1},
                "backend": {"type": "string"}, "model": {"type": "string"},
                "effort": {"type": ["string", "null"]}, "verdict": {"type": "string"},
                "inferred": {"type": "boolean"}, "summary": {"type": "string"},
                "question": {"type": "string"}, "reason": {"type": "string"},
                "gate_passed": {"type": "boolean"},
                "gate_violations": {"type": "array", "items": {"type": "string"}},
                "report_path": {"type": "string"}, "credits": {"type": ["number", "null"]},
                "resumed": {"type": "boolean"}, "clarified": {"type": "boolean"},
            },
        },
        "creditsSummary": {
            "type": "object",
            "additionalProperties": True,
            "properties": {
                "total_credits": {"type": ["number", "null"]},
                "total_cost_usd": {"type": ["number", "null"]},
                "by_model": {"type": "object", "additionalProperties": model_credits},
            },
        },
    }


def _job_admin_defs() -> dict[str, Any]:
    return {
        "acceptanceRecord": {
            "type": "object", "additionalProperties": True,
            "properties": {
                "accepted_at": {"type": "string"}, "note": {"type": "string"},
                "worktree_removed": {"type": "boolean"},
            },
        },
        "cancellationRecord": {
            "type": "object", "additionalProperties": True,
            "properties": {
                "status": {"type": "string"}, "requested_at": {"type": "string"},
                "cancelled_at": {"type": "string"}, "reason": {"type": "string"},
                "worktree_removed": {"type": "boolean"}, "keep_worktree": {"type": "boolean"},
            },
        },
        "revertRecord": {
            "type": "object", "additionalProperties": True,
            "properties": {
                "reverted_at": {"type": "string"}, "reason": {"type": "string"},
                "worktree_removed": {"type": "boolean"},
                "restored": {"type": "array", "items": {"type": "string"}},
                "deleted": {"type": "array", "items": {"type": "string"}},
                "skipped": {"type": "array", "items": {"type": "string"}},
            },
        },
        "budgetRecord": {
            "type": "object", "additionalProperties": True,
            "properties": {
                "exceeded": {"type": "boolean"}, "reason": {"type": "string"},
                "total_credits": {"type": ["number", "null"]},
                "max_credits": {"type": ["number", "null"]},
                "total_cost_usd": {"type": ["number", "null"]},
                "max_cost_usd": {"type": ["number", "null"]},
            },
        },
    }


def _nullable_ref(name: str) -> dict[str, Any]:
    return {"anyOf": [{"$ref": f"#/$defs/{name}"}, {"type": "null"}]}


def build_job_schema() -> dict[str, Any]:
    schema = _schema_header("job", "Relaypass job record", "Persisted Relaypass job.json state and artifacts.")
    schema.update({
        "required": ["job_id", "state", "cwd", "role", "backend", "model"],
        "additionalProperties": True,
        "properties": {
            "job_id": {"type": "string", "pattern": JOB_ID_RE.pattern},
            "created_at": {"type": "string"}, "updated_at": {"type": "string"},
            "state": {"type": "string"}, "cwd": {"type": "string"},
            "source_cwd": {"type": ["string", "null"]},
            "worktree_path": {"type": ["string", "null"]}, "use_worktree": {"type": "boolean"},
            "patch_path": {"type": ["string", "null"]}, "backup_dir": {"type": ["string", "null"]},
            "role": {"type": "string"}, "backend": {"type": "string"}, "model": {"type": "string"},
            "effort": {"type": ["string", "null"]}, "binary": {"type": ["string", "null"]},
            "allow_globs": {"type": "array", "items": {"type": "string"}},
            "deny_globs": {"type": "array", "items": {"type": "string"}},
            "audit_logs": {"type": "array", "items": {"type": "string"}},
            "verify_cmds": {"type": "array", "items": {"type": "string"}},
            "forbid_commit": {"type": "boolean"}, "allow_opaque": {"type": "boolean"},
            "allow_non_git": {"type": "boolean"}, "enforce_verify": {"type": "boolean"},
            "review": {"type": "boolean"},
            "max_output_tokens": {"type": ["integer", "null"], "minimum": 1},
            "max_model_request_retries": {"type": ["integer", "null"], "minimum": 0},
            "reviewer_backend": {"type": ["string", "null"]},
            "reviewer_model": {"type": ["string", "null"]},
            "reviewer_effort": {"type": ["string", "null"]},
            "max_fix_rounds": {"type": ["integer", "null"], "minimum": 0},
            "max_files_changed": {"type": ["integer", "null"], "minimum": 1},
            "max_diff_lines": {"type": ["integer", "null"], "minimum": 1},
            "block_secrets": {"type": "boolean"},
            "brief": {"type": "string"}, "native_session_id": {"type": ["string", "null"]},
            "initial_snapshot": {"type": "object"}, "gate_baseline": {"type": "object"},
            "touched_files": {"type": "array", "items": {"type": "string"}},
            "rounds": {"type": "array", "items": {"$ref": "#/$defs/roundRecord"}},
            "credits_summary": {"$ref": "#/$defs/creditsSummary"},
            "last_verify": _nullable_ref("verifySummary"), "last_review": _nullable_ref("reviewSummary"),
            "last_error": {
                "type": ["object", "null"],
                "properties": {
                    "code": {"type": "string"}, "message": {"type": "string"},
                    "details": {"type": "object"},
                },
            },
            "last_error_phase": {"type": ["string", "null"]},
            "acceptance": _nullable_ref("acceptanceRecord"),
            "cancellation": _nullable_ref("cancellationRecord"), "revert": _nullable_ref("revertRecord"),
            "budget": _nullable_ref("budgetRecord"),
        },
        "$defs": {**_job_round_defs(), **_job_summary_defs(), **_job_admin_defs()},
    })
    return schema


def _normalize_target(target: str) -> str:
    normalized = target.strip().lower()
    if normalized not in SCHEMA_TARGETS:
        raise RelayError(
            "invalid_args",
            f"Unknown schema target {target!r}; expected one of {', '.join(SCHEMA_TARGETS)}",
        )
    return normalized


def get_schema(target: str) -> dict[str, Any]:
    normalized = _normalize_target(target)
    if normalized == "config":
        return build_config_schema()
    if normalized == "flow":
        return build_flow_schema()
    return build_job_schema()


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction is not None and is_junction())


def _reject_linked_path(path: Path) -> None:
    absolute = path.absolute()
    linked = [str(candidate) for candidate in (absolute, *absolute.parents) if _is_link_or_junction(candidate)]
    if linked:
        raise RelayError("unsafe_path", f"Refusing to write through linked path(s): {', '.join(linked)}")


def export_schemas(target: str | None = None, *, output_dir: Path | None = None) -> dict[str, Any]:
    selected = (_normalize_target(target),) if target is not None else SCHEMA_TARGETS
    if output_dir is None:
        return {"schemas": {name: get_schema(name) for name in selected}, "written_files": []}
    _reject_linked_path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    resolved_dir = output_dir.resolve()
    _reject_linked_path(resolved_dir)
    paths = [resolved_dir / SCHEMA_FILENAMES[name] for name in selected]
    for path in paths:
        _reject_linked_path(path)
    for name, path in zip(selected, paths, strict=True):
        content = json.dumps(get_schema(name), indent=2, ensure_ascii=False) + "\n"
        path.write_text(content, encoding="utf-8", newline="\n")
    return {
        "output_dir": str(resolved_dir),
        "written_files": [str(path) for path in paths],
        "schemas": list(selected),
    }


def _matches_type(instance: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(instance, dict)
    if expected == "array":
        return isinstance(instance, list)
    if expected == "string":
        return isinstance(instance, str)
    if expected == "integer":
        return isinstance(instance, int) and not isinstance(instance, bool)
    if expected == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool) and math.isfinite(instance)
    if expected == "boolean":
        return isinstance(instance, bool)
    if expected == "null":
        return instance is None
    return False


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_json_equal(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_json_equal(left[key], right[key]) for key in left)
    if type(left) is not type(right) and not (
        isinstance(left, (int, float)) and isinstance(right, (int, float))
    ):
        return False
    return left == right


def _resolve_ref(root: dict[str, Any], reference: str) -> dict[str, Any] | None:
    if reference == "#":
        return root
    if not reference.startswith("#/"):
        return None
    current: Any = root
    for raw_part in reference[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current if isinstance(current, dict) else None


def _validate_object(instance: dict[str, Any], schema: dict[str, Any], root: dict[str, Any], path: str) -> list[str]:
    errors: list[str] = []
    for key in schema.get("required", []):
        if key not in instance:
            errors.append(f"{path}: missing required property {key!r}")
    if "minProperties" in schema and len(instance) < schema["minProperties"]:
        errors.append(f"{path}: must have at least {schema['minProperties']} properties")
    properties = schema.get("properties", {})
    for key, subschema in properties.items():
        if key in instance:
            errors.extend(_validate(instance[key], subschema, root, f"{path}.{key}"))
    additional = schema.get("additionalProperties", True)
    for key in sorted(set(instance) - set(properties)):
        if additional is False:
            errors.append(f"{path}: unknown property {key!r}")
        elif isinstance(additional, dict):
            errors.extend(_validate(instance[key], additional, root, f"{path}.{key}"))
    return errors


def _validate_array(instance: list[Any], schema: dict[str, Any], root: dict[str, Any], path: str) -> list[str]:
    errors: list[str] = []
    if "minItems" in schema and len(instance) < schema["minItems"]:
        errors.append(f"{path}: must have at least {schema['minItems']} items")
    items = schema.get("items")
    if isinstance(items, dict):
        for index, value in enumerate(instance):
            errors.extend(_validate(value, items, root, f"{path}[{index}]"))
    return errors


def _validate_string(instance: str, schema: dict[str, Any], path: str) -> list[str]:
    errors: list[str] = []
    if "minLength" in schema and len(instance) < schema["minLength"]:
        errors.append(f"{path}: must have length >= {schema['minLength']}")
    if "pattern" in schema and re.search(schema["pattern"], instance) is None:
        errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
    return errors


def _validate_minimum(instance: Any, schema: dict[str, Any], path: str) -> list[str]:
    if "minimum" not in schema or isinstance(instance, bool) or not isinstance(instance, (int, float)):
        return []
    if isinstance(instance, float) and not math.isfinite(instance):
        return [f"{path}: must be finite"]
    if instance < schema["minimum"]:
        return [f"{path}: must be >= {schema['minimum']}"]
    return []


def _validate_combinators(instance: Any, schema: dict[str, Any], root: dict[str, Any], path: str) -> list[str]:
    errors: list[str] = []
    if "oneOf" in schema:
        matches = sum(not _validate(instance, option, root, path) for option in schema["oneOf"])
        if matches != 1:
            errors.append(f"{path}: must match exactly one oneOf schema (matched {matches})")
    if "anyOf" in schema and not any(not _validate(instance, option, root, path) for option in schema["anyOf"]):
        errors.append(f"{path}: must match at least one anyOf schema")
    return errors


def _validate(instance: Any, schema: dict[str, Any], root: dict[str, Any], path: str) -> list[str]:
    errors: list[str] = []
    if "$ref" in schema:
        referenced = _resolve_ref(root, schema["$ref"])
        if referenced is None:
            return [f"{path}: unresolvable reference {schema['$ref']!r}"]
        errors.extend(_validate(instance, referenced, root, path))
    expected = schema.get("type")
    if expected is not None:
        allowed = [expected] if isinstance(expected, str) else expected
        if not any(_matches_type(instance, item) for item in allowed):
            return errors + [f"{path}: expected type {'/'.join(allowed)}"]
    if "const" in schema and not _json_equal(instance, schema["const"]):
        errors.append(f"{path}: expected constant {schema['const']!r}")
    if "enum" in schema and not any(_json_equal(instance, option) for option in schema["enum"]):
        errors.append(f"{path}: expected one of {schema['enum']!r}")
    if isinstance(instance, dict):
        errors.extend(_validate_object(instance, schema, root, path))
    if isinstance(instance, list):
        errors.extend(_validate_array(instance, schema, root, path))
    if isinstance(instance, str):
        errors.extend(_validate_string(instance, schema, path))
    errors.extend(_validate_minimum(instance, schema, path))
    errors.extend(_validate_combinators(instance, schema, root, path))
    return errors


def validate_against_schema(instance: Any, schema: dict[str, Any]) -> list[str]:
    return _validate(instance, schema, schema, "$")
