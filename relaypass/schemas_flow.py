"""Shared schema metadata and builders for config and flow inputs."""

from __future__ import annotations

from typing import Any

from .config import BOOL_KEYS, BUILTIN_DEFAULTS, INT_KEYS, KEY_ALIASES, LIST_KEYS, STR_KEYS, WORKTREE_MODE_KEYS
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
        "anyOf": [
            {"required": ["backend"]},
            {"required": ["profile"]},
        ],
        "additionalProperties": False,
        "properties": {
            "profile": {"type": "string", "minLength": 1},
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
            "block_secrets": {"type": "boolean", "default": False},
            "max_files_changed": {"type": ["integer", "null"], "minimum": 1},
            "max_diff_lines": {"type": ["integer", "null"], "minimum": 1},
            "resume_reviewer": {"type": ["boolean", "null"]},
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
            "require_approval": {"type": "boolean", "default": False},
            "approval_summary": {"type": "string"},
        },
    }


def _flow_step_schemas() -> dict[str, Any]:
    run = _step_common("run", ["id", "kind", "agent", "prompt"])
    run["properties"]["agent"] = {"type": "string", "minLength": 1}
    cycle = _step_common("cycle", ["id", "kind", "agent", "prompt"])
    cycle["properties"].update({
        "agent": {"type": "string", "minLength": 1},
        "reviewer": {"type": "string", "minLength": 1},
        "reviewers": {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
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
                    "shared_worktree": {"type": "boolean", "default": False},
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
