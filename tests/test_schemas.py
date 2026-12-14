"""Offline tests for generated IDE schemas and the stdlib validator."""

from __future__ import annotations

import json
import math
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from relaypass import config, flow_spec
from relaypass import runner as runner_mod
from relaypass.core import RelayError
from relaypass.init_cmd import build_starter_profile_toml
from relaypass.schemas import (
    SCHEMA_FILENAMES,
    SCHEMA_TARGETS,
    build_config_schema,
    build_flow_schema,
    build_job_schema,
    export_schemas,
    get_schema,
    validate_against_schema,
)
from relaypass.store import JobStore

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("target", "builder"),
    [("config", build_config_schema), ("flow", build_flow_schema)],
)
def test_static_schema_has_zero_drift(target: str, builder: Any) -> None:
    expected = json.dumps(builder(), indent=2, ensure_ascii=False) + "\n"
    static_path = ROOT / "docs" / "schemas" / SCHEMA_FILENAMES[target]
    assert static_path.read_bytes() == expected.encode("utf-8")


def test_config_schema_declares_every_runtime_key_and_alias() -> None:
    properties = build_config_schema()["$defs"]["profileSection"]["properties"]
    expected = config.SCALAR_KEYS | config.LIST_KEYS | set(config.KEY_ALIASES) | {"allow_commit"}
    assert expected <= set(properties)
    for alias, canonical in config.KEY_ALIASES.items():
        assert canonical in properties[alias]["description"]
        assert properties[alias].get("type") == properties[canonical].get("type")
        assert properties[alias].get("oneOf") == properties[canonical].get("oneOf")
    assert properties["allow_commit"]["default"] is False
    assert properties["max_fix_rounds"]["minimum"] == 0
    assert properties["timeout"]["minimum"] == 1


def test_flow_schema_declares_every_runtime_key() -> None:
    schema = build_flow_schema()
    assert flow_spec._FLOW_KEYS <= set(schema["properties"]["flow"]["properties"])
    assert flow_spec._AGENT_KEYS <= set(schema["$defs"]["agentSpec"]["properties"])
    for kind, keys in flow_spec._KIND_STEP_KEYS.items():
        assert keys <= set(schema["$defs"][f"{kind}Step"]["properties"])


def test_starter_profile_toml_validates() -> None:
    source = build_starter_profile_toml(available_backends=["fake"])
    assert validate_against_schema(tomllib.loads(source), build_config_schema()) == []


def test_config_profiles_and_string_aliases_validate() -> None:
    data = tomllib.loads("""
[defaults]
allow_globs = "src/**/*.py"
verify_cmd = "pytest"
allow_commit = false

[profiles.review]
backend = "fake"
deny_globs = [".env"]
audit_log_unchanged = "audit.log"
""")
    assert validate_against_schema(data, build_config_schema()) == []


@pytest.mark.parametrize(
    "source",
    [
        "unknown = true",
        "[defaults]\nunknown = true",
        "[defaults]\ntimeout = true",
        "[defaults]\ntimeout = 0",
        "[defaults]\nallow = [\"*.py\", 1]",
    ],
)
def test_invalid_config_is_rejected(source: str) -> None:
    errors = validate_against_schema(tomllib.loads(source), build_config_schema())
    assert errors


def test_config_schema_supports_worktree_mode_and_protect_default_branch() -> None:
    data = tomllib.loads("""
[defaults]
worktree_mode = "auto"
protect_default_branch = true
""")
    assert validate_against_schema(data, build_config_schema()) == []

    invalid_mode = tomllib.loads("""
[defaults]
worktree_mode = "sometimes"
""")
    assert validate_against_schema(invalid_mode, build_config_schema())


def test_resolved_config_accepts_and_rejects_worktree_mode(tmp_path: Path) -> None:
    good = tmp_path / "good-worktree.toml"
    good.write_text(
        '[defaults]\nworktree_mode = "always"\nprotect_default_branch = true\n', encoding="utf-8"
    )
    resolved = config.resolve_config(config_path=good)["resolved"]
    assert resolved["worktree_mode"] == "always"
    assert resolved["protect_default_branch"] is True

    bad = tmp_path / "bad-worktree.toml"
    bad.write_text('[defaults]\nworktree_mode = "sometimes"\n', encoding="utf-8")
    with pytest.raises(RelayError) as exc:
        config.resolve_config(config_path=bad)
    assert exc.value.code == "config_invalid_type"


def test_example_flow_toml_validates() -> None:
    source = (ROOT / "examples" / "flow_pipeline.toml").read_text(encoding="utf-8")
    assert validate_against_schema(tomllib.loads(source), build_flow_schema()) == []


def _flow_data() -> dict[str, Any]:
    return {
        "flow": {"id": "valid-flow"},
        "agents": {"worker": {"backend": "fake"}},
        "steps": [{"id": "first", "kind": "run", "agent": "worker", "prompt": "Work"}],
    }


@pytest.mark.parametrize(
    "step",
    [
        {"id": "run", "kind": "run", "agent": "worker", "prompt": "Run"},
        {
            "id": "cycle", "kind": "cycle", "agent": "worker", "reviewer": "worker",
            "prompt": "Cycle", "max_fix_rounds": 0,
        },
        {
            "id": "synth", "kind": "synthesize", "agents": ["worker"],
            "synthesizer": "worker", "prompt": "Synthesize",
        },
    ],
)
def test_each_flow_step_kind_validates(step: dict[str, Any]) -> None:
    data = _flow_data()
    data["steps"] = [step]
    assert validate_against_schema(data, build_flow_schema()) == []


def _invalid_flow(case: str) -> dict[str, Any]:
    data = _flow_data()
    if case == "missing_agents":
        del data["agents"]
    elif case == "empty_agents":
        data["agents"] = {}
    elif case == "empty_steps":
        data["steps"] = []
    elif case == "bad_flow_id":
        data["flow"]["id"] = "../bad"
    elif case == "bad_role":
        data["agents"]["worker"]["role"] = "owner"
    elif case == "bad_kind":
        data["steps"][0]["kind"] = "unknown"
    elif case == "run_unknown":
        data["steps"][0]["unknown"] = True
    elif case == "cycle_unknown":
        data["steps"] = [{
            "id": "cycle", "kind": "cycle", "agent": "worker", "prompt": "Work", "unknown": True,
        }]
    elif case == "synthesize_unknown":
        data["steps"] = [{
            "id": "synth", "kind": "synthesize", "agents": ["worker"],
            "synthesizer": "worker", "prompt": "Work", "unknown": True,
        }]
    elif case == "synthesize_empty_agents":
        data["steps"] = [{
            "id": "synth", "kind": "synthesize", "agents": [],
            "synthesizer": "worker", "prompt": "Work",
        }]
    return data


@pytest.mark.parametrize(
    "case",
    [
        "missing_agents", "empty_agents", "empty_steps", "bad_flow_id", "bad_role", "bad_kind",
        "run_unknown", "cycle_unknown", "synthesize_unknown", "synthesize_empty_agents",
    ],
)
def test_invalid_flow_is_rejected(case: str) -> None:
    assert validate_against_schema(_invalid_flow(case), build_flow_schema())


def test_real_cycle_job_record_validates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    script = tmp_path / "fake-script.json"
    script.write_text(json.dumps([
        {"expect_role": "worker", "response": "Done.\nRELAY_STATUS: DONE", "credits": 0.1},
        {"expect_role": "reviewer", "response": "Clean.\nREVIEW_VERDICT: PASS", "credits": 0.2},
    ]), encoding="utf-8")
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script))
    store = JobStore(tmp_path / "state")
    result = runner_mod.run_cycle(
        store,
        cwd=tmp_path,
        brief="Exercise persisted job schema",
        backend="fake",
        reviewer_backend="fake",
        enforce_verify=True,
        verify_cmds=[f'"{sys.executable}" --version'],
        allow_non_git=True,
        quiet=True,
    )
    job = store.load_job(result["job_id"])
    assert job["last_verify"]["passed"] is True
    assert job["last_review"]["verdict"] == "PASS"
    assert validate_against_schema(job, build_job_schema()) == []


def test_job_required_fields_and_round_types_are_enforced() -> None:
    job = {
        "job_id": "job-1", "state": "running", "cwd": ".",
        "role": "worker", "backend": "fake", "model": "fake-worker", "rounds": [],
    }
    assert validate_against_schema(job, build_job_schema()) == []
    missing = dict(job)
    del missing["job_id"]
    assert validate_against_schema(missing, build_job_schema())
    wrong_rounds = {**job, "rounds": {}}
    assert validate_against_schema(wrong_rounds, build_job_schema())


def test_validator_boolean_and_numeric_semantics() -> None:
    assert validate_against_schema(True, {"type": "boolean"}) == []
    assert validate_against_schema(True, {"type": "integer"})
    assert validate_against_schema(True, {"type": "number"})
    assert validate_against_schema(1, {"const": True})
    assert validate_against_schema(math.inf, {"type": "number", "minimum": 0})
    assert validate_against_schema(math.nan, {"type": "number"})
    sibling_schema = {"$defs": {"s": {"type": "string"}}, "$ref": "#/$defs/s", "minLength": 3}
    assert validate_against_schema("ok", sibling_schema)
    assert validate_against_schema("okay", sibling_schema) == []


def test_get_schema_normalizes_target_and_rejects_unknown() -> None:
    assert get_schema(" Flow ") == build_flow_schema()
    with pytest.raises(RelayError) as caught:
        get_schema("unknown")
    assert caught.value.code == "invalid_args"


def test_export_without_output_dir_returns_selected_schemas() -> None:
    result = export_schemas()
    assert set(result["schemas"]) == set(SCHEMA_TARGETS)
    assert result["written_files"] == []


def test_export_single_and_all_targets(tmp_path: Path) -> None:
    single = export_schemas("config", output_dir=tmp_path / "single")
    assert single["schemas"] == ["config"]
    assert [Path(path).name for path in single["written_files"]] == [SCHEMA_FILENAMES["config"]]
    assert Path(single["written_files"][0]).is_file()

    exported = export_schemas(output_dir=tmp_path / "all")
    assert exported["schemas"] == list(SCHEMA_TARGETS)
    assert {Path(path).name for path in exported["written_files"]} == set(SCHEMA_FILENAMES.values())
    for path in exported["written_files"]:
        assert Path(path).read_bytes().endswith(b"\n")


def test_export_rejects_symlinked_output_dir(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    try:
        linked.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable on this platform")
    with pytest.raises(RelayError) as caught:
        export_schemas(output_dir=linked)
    assert caught.value.code == "unsafe_path"
