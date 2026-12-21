"""Offline tests for declarative TOML DAG workflows."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from relaypass import flow as flow_mod
from relaypass.core import RelayError
from relaypass.events import load_flow_checkpoint
from relaypass.flow_spec import (
    FlowSpec,
    StepSpec,
    execution_layers,
    load_flow_spec,
    parse_flow_spec,
    run_flow_spec,
    spec_to_mermaid,
)


def _data() -> dict[str, Any]:
    return {
        "flow": {"id": "test-flow"},
        "agents": {"reader": {"backend": "fake", "role": "readonly", "allow_non_git": True}},
        "steps": [{"id": "a", "kind": "run", "agent": "reader", "prompt": "A"}],
    }


def _diamond() -> dict[str, Any]:
    data = _data()
    data["steps"] = [
        {"id": "A", "kind": "run", "agent": "reader", "prompt": "A"},
        {"id": "B", "kind": "run", "agent": "reader", "prompt": "B", "depends_on": ["A"]},
        {"id": "C", "kind": "run", "agent": "reader", "prompt": "C", "depends_on": ["A"]},
        {"id": "D", "kind": "run", "agent": "reader", "prompt": "D", "depends_on": ["B", "C"]},
    ]
    return data


def _payload(job_id: str, brief: str, outcome: dict[str, Any], tmp_path: Path) -> dict[str, Any]:
    response_path = ""
    if "response_text" in outcome:
        response_path = str(tmp_path / f"{job_id}-response.txt")
        Path(response_path).write_text(str(outcome["response_text"]), encoding="utf-8")
    return {
        "job_id": job_id,
        "state": outcome.get("state", "completed"),
        "backend": "fake",
        "model": "fake-worker",
        "role": "readonly",
        "touched_files": list(outcome.get("touched_files", [])),
        "last_round": {
            "kind": "run",
            "backend": "fake",
            "model": "fake-worker",
            "role": "readonly",
            "duration_ms": 1,
            "response_path": response_path,
            "parsed": {"status": "DONE", "summary": outcome.get("summary", brief)},
            "gate": {"passed": outcome.get("gate_passed", True)},
        },
    }


def _install_run_router(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    calls: list[str],
    outcomes: dict[str, dict[str, Any]],
) -> None:
    def start_job(*_args: Any, brief: str, job_id: str | None = None, **_kwargs: Any) -> dict[str, Any]:
        calls.append(brief)
        key = next((prefix for prefix in outcomes if brief == prefix or brief.startswith(prefix + " ")), brief)
        jid = job_id or f"job-{len(calls)}"
        return _payload(jid, brief, outcomes[key], tmp_path)

    monkeypatch.setattr(flow_mod, "start_job", start_job)


def test_example_loads_renders_and_executes_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    path = Path(__file__).parents[1] / "examples" / "flow_pipeline.toml"

    spec = load_flow_spec(path)
    preview = run_flow_spec(spec, cwd=tmp_path, dry_run=True)
    result = run_flow_spec(spec, cwd=tmp_path, state_dir=tmp_path / "state")

    assert preview["layers"] == [["architecture", "risks"], ["report"]]
    assert preview["steps"] == 3 and "flowchart TD" in preview["mermaid"]
    assert result["ok"] is True and result["flow_id"] == "feature-audit"
    assert result["completed_steps"] == ["architecture", "risks", "report"]
    assert set(result["steps"]) == {"architecture", "risks", "report"}
    assert "n0 --> n2" in spec_to_mermaid(spec) and "n1 --> n2" in spec_to_mermaid(spec)


def test_diamond_topological_layers_preserve_declaration_order() -> None:
    spec = parse_flow_spec(_diamond())

    assert [[step.id for step in layer] for layer in execution_layers(spec)] == [["A"], ["B", "C"], ["D"]]


def test_template_fields_are_interpolated_into_downstream_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data()
    data["steps"] = [
        {"id": "a", "kind": "run", "agent": "reader", "prompt": "A"},
        {
            "id": "b",
            "kind": "run",
            "agent": "reader",
            "depends_on": ["a"],
            "prompt": "B {{steps.a.summary}} {{steps.a.response_text}} {{steps.a.job_id}} {{steps.a.state}}",
        },
    ]
    calls: list[str] = []
    _install_run_router(
        monkeypatch,
        tmp_path,
        calls,
        {"A": {"summary": "short summary", "response_text": "full response"}, "B": {}},
    )

    result = run_flow_spec(parse_flow_spec(data), cwd=tmp_path, state_dir=tmp_path / "state")

    assert result["ok"] is True
    assert calls[1].startswith("B short summary full response job-1 completed")
    assert result["steps"]["a"]["summary"] == "short summary"


def test_cycle_detection_in_parser_and_execution_layers() -> None:
    data = _data()
    data["steps"] = [
        {"id": "A", "kind": "run", "agent": "reader", "prompt": "A", "depends_on": ["B"]},
        {"id": "B", "kind": "run", "agent": "reader", "prompt": "B", "depends_on": ["A"]},
    ]
    with pytest.raises(RelayError) as exc:
        parse_flow_spec(data)
    assert exc.value.code == "flow_spec_invalid"

    cyclic = FlowSpec(
        agents={},
        steps=(
            StepSpec(id="A", kind="run", prompt="A", depends_on=("B",)),
            StepSpec(id="B", kind="run", prompt="B", depends_on=("A",)),
        ),
    )
    with pytest.raises(RelayError) as exc:
        execution_layers(cyclic)
    assert exc.value.code == "flow_spec_cycle"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda data: data["steps"][0].update(agent="missing"),
        lambda data: data["steps"][0].update(depends_on=["missing"]),
        lambda data: data["steps"].append(copy.deepcopy(data["steps"][0])),
        lambda data: data["steps"][0].update(depends_on=["a"]),
        lambda data: data["steps"][0].update(prompt="{{steps.other.summary}}"),
        lambda data: data["steps"].append({
            "id": "b", "kind": "run", "agent": "reader", "depends_on": ["a"],
            "prompt": "{{steps.a.unknown}}",
        }),
        lambda data: data.update(unexpected=True),
        lambda data: data["agents"]["reader"].update(unexpected=True),
        lambda data: data["steps"][0].update(unexpected=True),
    ],
)
def test_fail_closed_validation(mutate: Any) -> None:
    data = _data()
    mutate(data)

    with pytest.raises(RelayError) as exc:
        parse_flow_spec(data)

    assert exc.value.code == "flow_spec_invalid"


def test_load_flow_spec_wraps_missing_invalid_toml_and_unknown_keys(tmp_path: Path) -> None:
    with pytest.raises(RelayError) as exc:
        load_flow_spec(tmp_path / "missing.toml")
    assert exc.value.code == "flow_spec_invalid"

    path = tmp_path / "flow.toml"
    path.write_text("not valid = [", encoding="utf-8")
    with pytest.raises(RelayError) as exc:
        load_flow_spec(path)
    assert exc.value.code == "flow_spec_invalid"

    path.write_text('[agents.reader]\nbackend = "fake"\nunknown = true\n', encoding="utf-8")
    with pytest.raises(RelayError) as exc:
        load_flow_spec(path)
    assert exc.value.code == "flow_spec_invalid"


def test_dry_run_has_zero_backend_calls_and_returns_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_flow(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("dry run must not open a flow or invoke a backend")

    monkeypatch.setattr("relaypass.flow_spec.flow", unexpected_flow)
    result = run_flow_spec(parse_flow_spec(_diamond()), cwd=tmp_path, dry_run=True)

    assert result["dry_run"] is True and result["steps"] == 4
    assert result["layers"] == [["A"], ["B", "C"], ["D"]]
    assert result["flow_id"] == "test-flow" and result["mermaid"].startswith("flowchart TD\n")


def test_failure_stops_downstream_and_resume_skips_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data()
    data["flow"]["id"] = "resume-flow"
    data["steps"] = [
        {"id": "a", "kind": "run", "agent": "reader", "prompt": "A"},
        {"id": "b", "kind": "run", "agent": "reader", "prompt": "B", "depends_on": ["a"]},
        {"id": "c", "kind": "run", "agent": "reader", "prompt": "C", "depends_on": ["b"]},
    ]
    spec = parse_flow_spec(data)
    state = tmp_path / "state"
    calls: list[str] = []
    _install_run_router(
        monkeypatch,
        tmp_path,
        calls,
        {"A": {"summary": "A original"}, "B": {"state": "gate_failed", "gate_passed": False}},
    )

    first = run_flow_spec(spec, cwd=tmp_path, state_dir=state)

    assert first["ok"] is False and first["completed_steps"] == ["a"] and first["failed_steps"] == ["b"]
    assert set(first["steps"]) == {"a", "b"} and calls == ["A", "B"]

    _install_run_router(monkeypatch, tmp_path, calls, {"B": {"summary": "B fixed"}, "C": {}})
    resumed = run_flow_spec(spec, cwd=tmp_path, state_dir=state, resume_from="resume-flow")

    assert calls == ["A", "B", "B", "C"]
    assert resumed["ok"] is True and resumed["completed_steps"] == ["a", "b", "c"]
    assert resumed["steps"]["a"]["job_id"] == first["steps"]["a"]["job_id"]
    assert resumed["steps"]["a"]["summary"] == "A original"


@pytest.mark.parametrize("state", ["verify_failed", "need_input", "review_failed", "budget_exceeded"])
def test_non_ok_dag_step_stops_downstream_and_is_not_checkpointed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    flow_id = f"stop-{state}"
    data = _data()
    data["flow"]["id"] = flow_id
    data["steps"] = [
        {"id": "A", "kind": "run", "agent": "reader", "prompt": "A"},
        {"id": "B", "kind": "run", "agent": "reader", "prompt": "B", "depends_on": ["A"]},
    ]
    spec = parse_flow_spec(data)
    state_dir = tmp_path / f"state-{state}"
    calls: list[str] = []
    _install_run_router(
        monkeypatch, tmp_path, calls, {"A": {"state": state, "gate_passed": True}, "B": {}}
    )

    result = run_flow_spec(spec, cwd=tmp_path, state_dir=state_dir)

    assert calls == ["A"]
    assert result["ok"] is False and result["completed_steps"] == [] and result["failed_steps"] == ["A"]
    assert result["steps"]["A"]["gate_passed"] is True and result["steps"]["A"]["ok"] is False
    assert "B" not in result["steps"]
    assert "A" not in load_flow_checkpoint(state_dir, flow_id)["completed_stages"]

    calls.clear()
    _install_run_router(monkeypatch, tmp_path, calls, {"A": {"summary": "A fixed"}, "B": {"summary": "B done"}})
    resumed = run_flow_spec(spec, cwd=tmp_path, state_dir=state_dir, resume_from=flow_id)

    assert calls == ["A", "B"]
    assert resumed["ok"] is True and resumed["completed_steps"] == ["A", "B"] and resumed["failed_steps"] == []
    assert set(load_flow_checkpoint(state_dir, flow_id)["completed_stages"]) == {"A", "B"}


def test_cycle_and_synthesize_steps_execute_with_fake_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAYPASS_FAKE_SCRIPT", raising=False)
    data = _data()
    data["agents"]["worker"] = {"backend": "fake", "allow_non_git": True}
    data["steps"] = [
        {"id": "cycle", "kind": "cycle", "agent": "worker", "prompt": "Cycle", "max_fix_rounds": 0},
        {
            "id": "synthesis",
            "kind": "synthesize",
            "agents": ["reader", "reader"],
            "synthesizer": "reader",
            "prompt": "Synthesize",
        },
    ]

    result = run_flow_spec(parse_flow_spec(data), cwd=tmp_path, state_dir=tmp_path / "state")

    assert result["ok"] is True and result["completed_steps"] == ["cycle", "synthesis"]
    assert result["steps"]["cycle"]["state"] == "completed"
    assert result["steps"]["synthesis"]["state"] == "completed"
    assert result["summary"]["total_steps"] == 4


def test_agent_options_parse_and_reject_invalid_types() -> None:
    data = _data()
    data["agents"]["worker"] = {
        "backend": "fake",
        "block_secrets": True,
        "max_files_changed": 3,
        "max_diff_lines": 40,
        "resume_reviewer": False,
    }
    spec = parse_flow_spec(data)
    worker = spec.agents["worker"]
    assert worker.block_secrets is True
    assert worker.max_files_changed == 3 and worker.max_diff_lines == 40
    assert worker.resume_reviewer is False

    defaults = parse_flow_spec(_data()).agents["reader"]
    assert defaults.block_secrets is False
    assert defaults.max_files_changed is None and defaults.max_diff_lines is None
    assert defaults.resume_reviewer is None

    invalid_values = (
        {"block_secrets": "yes"},
        {"block_secrets": 1},
        {"resume_reviewer": "yes"},
        {"resume_reviewer": 1},
        {"max_files_changed": True},
        {"max_files_changed": 0},
        {"max_files_changed": "3"},
        {"max_diff_lines": False},
        {"max_diff_lines": 0},
        {"max_diff_lines": -1},
        {"max_diff_lines": 1.5},
    )
    for override in invalid_values:
        bad = _data()
        bad["agents"]["reader"].update(override)
        with pytest.raises(RelayError) as exc:
            parse_flow_spec(bad)
        assert exc.value.code == "flow_spec_invalid"


def test_agent_options_are_forwarded_to_start_job_and_run_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data()
    data["agents"] = {
        "worker": {
            "backend": "fake",
            "block_secrets": True,
            "max_files_changed": 3,
            "max_diff_lines": 40,
            "resume_reviewer": False,
        },
        "reviewer": {"backend": "fake", "role": "readonly", "resume_reviewer": True},
    }
    data["steps"] = [
        {"id": "a", "kind": "run", "agent": "worker", "prompt": "A"},
        {"id": "b", "kind": "cycle", "agent": "worker", "reviewer": "reviewer", "prompt": "B"},
        {"id": "c", "kind": "cycle", "agent": "worker", "prompt": "C"},
    ]
    run_calls: list[dict[str, Any]] = []
    cycle_calls: list[dict[str, Any]] = []

    def fake_start_job(*_args: Any, brief: str, job_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
        run_calls.append(kwargs)
        return _payload(job_id or "job-run", brief, {}, tmp_path)

    def fake_run_cycle(*_args: Any, brief: str, job_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
        cycle_calls.append(kwargs)
        return _payload(job_id or "job-cycle", brief, {}, tmp_path)

    monkeypatch.setattr(flow_mod, "start_job", fake_start_job)
    monkeypatch.setattr(flow_mod, "run_cycle", fake_run_cycle)
    monkeypatch.setattr(flow_mod.JobStore, "load_job", lambda *_args, **_kwargs: {"rounds": []})

    result = run_flow_spec(parse_flow_spec(data), cwd=tmp_path, state_dir=tmp_path / "state")

    assert result["ok"] is True
    assert run_calls[0]["block_secrets"] is True
    assert run_calls[0]["max_files_changed"] == 3 and run_calls[0]["max_diff_lines"] == 40
    assert "resume_reviewer" not in run_calls[0]
    assert cycle_calls[0]["block_secrets"] is True
    assert cycle_calls[0]["max_files_changed"] == 3 and cycle_calls[0]["max_diff_lines"] == 40
    assert cycle_calls[0]["resume_reviewer"] is True
    assert cycle_calls[1]["resume_reviewer"] is False


def test_worktree_path_template_renders_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = _data()
    data["agents"]["reader"]["allow_non_git"] = True
    data["steps"] = [{"id": "a", "kind": "run", "agent": "reader", "prompt": "A CWD={{ worktree_path }}"}]
    calls: list[str] = []
    _install_run_router(monkeypatch, tmp_path, calls, {"A": {}})

    result = run_flow_spec(parse_flow_spec(data), cwd=tmp_path, state_dir=tmp_path / "state")

    assert result["ok"] is True
    assert calls == [f"A CWD={tmp_path}"]


_PROFILE_CONFIG = """
[profiles.reviewer]
backend = "fake"
model = "profile-model"
effort = "high"
timeout = 321
block_secrets = true
max_files_changed = 7
max_diff_lines = 99
allow = ["src/**"]
deny = ["secrets/**", "shared/**"]
audit_logs = ["package-lock.json", "shared.lock"]
verify_cmds = ["pytest -q"]
worktree = true
forbid_commit = false
allow_non_git = true
enforce_verify = true
"""


def _profile_data(agent: dict[str, Any]) -> dict[str, Any]:
    return {
        "agents": {"worker": agent},
        "steps": [{"id": "a", "kind": "run", "agent": "worker", "prompt": "A"}],
    }


def _write_config(tmp_path: Path, content: str = _PROFILE_CONFIG) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(content, encoding="utf-8")
    return path


def test_agent_inherits_profile_settings(tmp_path: Path) -> None:
    config = _write_config(tmp_path)

    spec = parse_flow_spec(_profile_data({"profile": "reviewer"}), config_path=config)
    worker = spec.agents["worker"]

    assert worker.backend == "fake"
    assert worker.model == "profile-model"
    assert worker.effort == "high"
    assert worker.timeout == 321
    assert worker.block_secrets is True
    assert worker.max_files_changed == 7
    assert worker.max_diff_lines == 99
    assert worker.allow == ("src/**",)
    assert worker.deny == ("secrets/**", "shared/**")
    assert worker.audit_logs == ("package-lock.json", "shared.lock")
    assert worker.verify_cmds == ("pytest -q",)
    assert worker.worktree is True
    assert worker.forbid_commit is False
    assert worker.allow_non_git is True
    assert worker.enforce_verify is True
    assert worker.role == "worker"
    assert worker.resume_reviewer is None


def test_agent_overrides_profile_scalars_and_unions_protective_lists(tmp_path: Path) -> None:
    config = _write_config(tmp_path)
    agent_table = {
        "profile": "reviewer",
        "backend": "fake",
        "model": "agent-model",
        "effort": "low",
        "timeout": 60,
        "block_secrets": False,
        "max_files_changed": 2,
        "max_diff_lines": 10,
        "allow": ["docs/**"],
        "deny": ["shared/**", "extra/**"],
        "audit_logs": ["agent.lock"],
        "verify_cmds": ["ruff check"],
        "worktree": False,
        "forbid_commit": True,
        "allow_non_git": False,
        "enforce_verify": False,
    }

    worker = parse_flow_spec(_profile_data(agent_table), config_path=config).agents["worker"]

    assert worker.model == "agent-model"
    assert worker.effort == "low"
    assert worker.timeout == 60
    assert worker.block_secrets is False
    assert worker.max_files_changed == 2
    assert worker.max_diff_lines == 10
    assert worker.allow == ("docs/**",)
    assert worker.deny == ("secrets/**", "shared/**", "extra/**")
    assert worker.audit_logs == ("package-lock.json", "shared.lock", "agent.lock")
    assert worker.verify_cmds == ("ruff check",)
    assert worker.worktree is False
    assert worker.forbid_commit is True
    assert worker.allow_non_git is False
    assert worker.enforce_verify is False

    cleared = parse_flow_spec(
        _profile_data({"profile": "reviewer", "allow": [], "verify_cmds": []}), config_path=config
    ).agents["worker"]
    assert cleared.allow == ()
    assert cleared.verify_cmds == ()
    assert cleared.deny == ("secrets/**", "shared/**")
    assert cleared.audit_logs == ("package-lock.json", "shared.lock")


def test_missing_profile_reports_flow_spec_invalid_with_cause(tmp_path: Path) -> None:
    config = _write_config(tmp_path, '[profiles.present]\nbackend = "fake"\n')

    with pytest.raises(RelayError) as exc:
        parse_flow_spec(_profile_data({"profile": "ghost"}), config_path=config)

    assert exc.value.code == "flow_spec_invalid"
    assert exc.value.details == {"profile": "ghost", "cause": "profile_not_found"}


@pytest.mark.parametrize(
    ("content", "cause"),
    [
        ("not valid = [", "config_parse_error"),
        ("unexpected = 1", "config_unknown_key"),
        ('[profiles.p]\nbackend = 42\n', "config_invalid_type"),
    ],
)
def test_profile_config_errors_wrap_as_flow_spec_invalid(
    tmp_path: Path, content: str, cause: str
) -> None:
    config = _write_config(tmp_path, content)

    with pytest.raises(RelayError) as exc:
        parse_flow_spec(_profile_data({"profile": "p"}), config_path=config)

    assert exc.value.code == "flow_spec_invalid"
    assert exc.value.details == {"profile": "p", "cause": cause}


def test_missing_explicit_config_path_wraps_as_flow_spec_invalid(tmp_path: Path) -> None:
    with pytest.raises(RelayError) as exc:
        parse_flow_spec(_profile_data({"profile": "p"}), config_path=tmp_path / "missing.toml")

    assert exc.value.code == "flow_spec_invalid"
    assert exc.value.details == {"profile": "p", "cause": "config_not_found"}


def test_profile_without_backend_requires_explicit_override(tmp_path: Path) -> None:
    config = _write_config(tmp_path, '[profiles.nobackend]\nmodel = "m"\n')

    with pytest.raises(RelayError) as exc:
        parse_flow_spec(_profile_data({"profile": "nobackend"}), config_path=config)
    assert exc.value.code == "flow_spec_invalid"
    assert "agents.worker.backend is required" in exc.value.message

    worker = parse_flow_spec(
        _profile_data({"profile": "nobackend", "backend": "fake"}), config_path=config
    ).agents["worker"]
    assert worker.backend == "fake"
    assert worker.model == "m"


def test_agent_with_neither_backend_nor_profile_is_invalid() -> None:
    with pytest.raises(RelayError) as exc:
        parse_flow_spec(_profile_data({"model": "m"}))

    assert exc.value.code == "flow_spec_invalid"
    assert "agents.worker.backend is required" in exc.value.message


@pytest.mark.parametrize("profile", ["", "   ", 1, None])
def test_invalid_profile_value_is_rejected(profile: Any) -> None:
    with pytest.raises(RelayError) as exc:
        parse_flow_spec(_profile_data({"profile": profile}))

    assert exc.value.code == "flow_spec_invalid"
    assert "agents.worker.profile" in exc.value.message


def test_agent_without_profile_does_not_read_config(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(**_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("agents without a profile must not resolve config")

    monkeypatch.setattr("relaypass.flow_spec.resolve_config", unexpected)
    spec = parse_flow_spec(_data())
    assert spec.agents["reader"].backend == "fake"


def test_load_flow_spec_resolves_config_from_config_cwd_vs_path_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    global_config = _write_config(tmp_path, "")
    monkeypatch.setenv("RELAYPASS_CONFIG", str(global_config))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".relaypass.toml").write_text(
        '[profiles.localtest]\nbackend = "fake"\nmodel = "repo-model"\n', encoding="utf-8"
    )
    flow_dir = tmp_path / "flows"
    flow_dir.mkdir()
    flow_source = (
        '[agents.worker]\nprofile = "localtest"\n\n'
        '[[steps]]\nid = "a"\nkind = "run"\nagent = "worker"\nprompt = "A"\n'
    )
    flow_path = flow_dir / "flow.toml"
    flow_path.write_text(flow_source, encoding="utf-8")

    with pytest.raises(RelayError) as exc:
        load_flow_spec(flow_path)
    assert exc.value.code == "flow_spec_invalid"
    assert exc.value.details == {"profile": "localtest", "cause": "profile_not_found"}

    from_cwd = load_flow_spec(flow_path, config_cwd=repo)
    assert from_cwd.agents["worker"].backend == "fake"
    assert from_cwd.agents["worker"].model == "repo-model"

    sibling_flow = repo / "flow.toml"
    sibling_flow.write_text(flow_source, encoding="utf-8")
    from_parent = load_flow_spec(sibling_flow)
    assert from_parent.agents["worker"].backend == "fake"
    assert from_parent.agents["worker"].model == "repo-model"
