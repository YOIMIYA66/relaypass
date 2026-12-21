"""Offline tests for the unified validate engine and the flow DAG graph renderer."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

from relaypass.core import RelayError
from relaypass.flow_graph import GRAPH_FORMATS, build_flow_graph, render_flow_graph
from relaypass.flow_spec import parse_flow_spec
from relaypass.validate import TARGETS, infer_target, render_validation_text, validate_file

ROOT = Path(__file__).resolve().parents[1]
VALID_FLOW = """
[flow]
id = "demo-flow"

[agents.worker]
backend = "fake"

[[steps]]
id = "plan"
kind = "run"
agent = "worker"
prompt = "Plan the work."

[[steps]]
id = "build"
kind = "run"
agent = "worker"
prompt = "Build it."
depends_on = ["plan"]
"""
VALID_CONFIG = """
[defaults]
backend = "fake"
reviewer_backend = "fake"

[profiles.quick]
backend = "fake"
verify_cmd = "pytest"
"""
VALID_JOB = {
    "job_id": "job-1", "state": "running", "cwd": ".", "role": "worker",
    "backend": "fake", "model": "fake-worker", "rounds": [],
}


def _write(tmp_path: Path, name: str, content: str) -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _spec(source: str):
    return parse_flow_spec(tomllib.loads(source))


# --------------------------------------------------------------------------- targets and valid files


def test_targets_and_infer_target(tmp_path: Path) -> None:
    assert TARGETS == ("auto", "config", "flow", "job")
    assert infer_target(tmp_path / "relaypass.toml") == "config"
    assert infer_target(tmp_path / ".relaypass.toml") == "config"
    assert infer_target(tmp_path / "RELAYPASS.TOML") == "config"
    assert infer_target(tmp_path / "job.json") == "job"
    assert infer_target(tmp_path / "flow.toml") == "flow"


def test_valid_config_flow_and_job_with_explicit_and_auto_targets(tmp_path: Path) -> None:
    config_path = _write(tmp_path, ".relaypass.toml", VALID_CONFIG)
    flow_path = _write(tmp_path, "flow.toml", VALID_FLOW)
    job_path = tmp_path / "job.json"
    job_path.write_text(json.dumps(VALID_JOB), encoding="utf-8")
    for path, target in ((config_path, "config"), (flow_path, "flow"), (job_path, "job")):
        for requested in (target, "auto"):
            report = validate_file(path, target=requested)
            assert report["valid"] is True, report
            assert report["target"] == target
            assert report["path"] == str(path.resolve())
            assert report["schema_errors"] == []
            assert report["semantic_errors"] == []
            assert report["warnings"] == []
            assert report["summary"] == {
                "schema_error_count": 0, "semantic_error_count": 0, "warning_count": 0,
            }


def test_real_example_flow_pipeline_is_valid() -> None:
    report = validate_file(ROOT / "examples" / "flow_pipeline.toml")
    assert report["valid"] is True, report
    assert report["warnings"] == []


def test_render_validation_text_reports_status_counts_and_items(tmp_path: Path) -> None:
    valid = validate_file(_write(tmp_path, "relaypass.toml", VALID_CONFIG), strict=True)
    text = render_validation_text(valid)
    assert text.startswith(f"VALID config: {valid['path']}\n")
    assert "schema errors: 0, semantic errors: 0, warnings: 0, strict" in text
    invalid = validate_file(_write(tmp_path, "broken.json", "[1, 2]"))
    text = render_validation_text(invalid)
    assert text.startswith("INVALID job: ")
    assert "\n  semantic errors:\n    - Invalid job file: the root must be an object" in text
    assert text.endswith("\n")


# --------------------------------------------------------------------------- schema errors


@pytest.mark.parametrize(
    ("name", "source", "fragment"),
    [
        ("relaypass.toml", "[defaults]\ntimeout = true\n", "$.defaults.timeout"),
        ("relaypass.toml", "[defaults]\nunknown = true\n", "unknown property 'unknown'"),
        ("flow.toml", "[agents.worker]\nbackend = 'fake'\n", "missing required property 'steps'"),
        ("flow.toml", VALID_FLOW.replace('kind = "run"', 'kind = "mystery"', 1), "$.steps[0]: must match exactly one oneOf"),
        ("flow.toml", VALID_FLOW.replace('agent = "worker"\n', "", 1), "$.steps[0]: must match exactly one oneOf"),
        ("flow.toml", VALID_FLOW.replace('prompt = "Plan the work."', 'prompt = "Plan"\nextra = 1'), "$.steps[0]: must match exactly one oneOf"),
    ],
)
def test_schema_errors_for_config_and_flow(
    tmp_path: Path, name: str, source: str, fragment: str
) -> None:
    report = validate_file(_write(tmp_path, name, source))
    assert report["valid"] is False
    assert any(fragment in error for error in report["schema_errors"]), report
    if name == "flow.toml":
        # The schema's oneOf collapses step errors, so the semantic layer must still name the cause.
        assert report["semantic_errors"], report


@pytest.mark.parametrize(
    "job",
    [
        {key: value for key, value in VALID_JOB.items() if key != "job_id"},
        {**VALID_JOB, "rounds": {}},
        {**VALID_JOB, "verify_cmds": "pytest"},
        {**VALID_JOB, "job_id": "../escape"},
    ],
)
def test_job_schema_errors(tmp_path: Path, job: dict[str, object]) -> None:
    path = tmp_path / "job.json"
    path.write_text(json.dumps(job), encoding="utf-8")
    report = validate_file(path)
    assert report["valid"] is False
    assert report["schema_errors"]
    assert report["warnings"] == []


# --------------------------------------------------------------------------- flow semantic errors


def _flow_with_steps(steps: str) -> str:
    return f'[flow]\nid = "sem"\n\n[agents.worker]\nbackend = "fake"\n\n{steps}'


def test_circular_depends_on_is_a_clean_semantic_error(tmp_path: Path) -> None:
    source = _flow_with_steps(
        '[[steps]]\nid = "a"\nkind = "run"\nagent = "worker"\nprompt = "A"\ndepends_on = ["b"]\n\n'
        '[[steps]]\nid = "b"\nkind = "run"\nagent = "worker"\nprompt = "B"\ndepends_on = ["a"]\n'
    )
    report = validate_file(_write(tmp_path, "flow.toml", source))
    assert report["valid"] is False
    assert report["schema_errors"] == []
    assert any("cycle" in error for error in report["semantic_errors"])
    assert report["summary"]["semantic_error_count"] == 1


@pytest.mark.parametrize(
    ("steps", "fragment"),
    [
        ('[[steps]]\nid = "a"\nkind = "run"\nagent = "ghost"\nprompt = "A"\n', "unknown agent 'ghost'"),
        (
            '[[steps]]\nid = "a"\nkind = "cycle"\nagent = "worker"\nreviewer = "ghost"\nprompt = "A"\n',
            "unknown agent 'ghost'",
        ),
        (
            '[[steps]]\nid = "a"\nkind = "run"\nagent = "worker"\nprompt = "Use {{steps.b.summary}}"\n',
            "references 'b' without declaring it in depends_on",
        ),
        ('[[steps]]\nid = "a"\nkind = "run"\nagent = "worker"\nprompt = "A"\ndepends_on = ["ghost"]\n', "unknown depends_on 'ghost'"),
    ],
)
def test_flow_reference_errors_are_preserved(tmp_path: Path, steps: str, fragment: str) -> None:
    report = validate_file(_write(tmp_path, "flow.toml", _flow_with_steps(steps)))
    assert report["valid"] is False
    assert any(fragment in error for error in report["semantic_errors"]), report


def test_invalid_toml_and_json_parse_errors_do_not_crash(tmp_path: Path) -> None:
    flow = validate_file(_write(tmp_path, "flow.toml", "[agents.worker\nbackend = "), target="flow")
    assert flow["valid"] is False
    assert flow["schema_errors"] == []
    assert len(flow["semantic_errors"]) == 1
    assert flow["semantic_errors"][0].startswith("Invalid TOML syntax")
    job = validate_file(_write(tmp_path, "job.json", '{"job_id": '))
    assert job["valid"] is False
    assert job["semantic_errors"][0].startswith("Invalid JSON syntax")
    config = validate_file(_write(tmp_path, "relaypass.toml", "defaults = ["), target="config")
    assert config["valid"] is False
    assert config["semantic_errors"][0].startswith("Invalid TOML syntax")


def test_non_object_json_root_is_rejected_cleanly(tmp_path: Path) -> None:
    report = validate_file(_write(tmp_path, "job.json", "[1, 2, 3]"))
    assert report["valid"] is False
    assert report["schema_errors"] == []
    assert report["summary"]["semantic_error_count"] == 1


# --------------------------------------------------------------------------- warnings and strict


def test_unknown_plugin_backend_warns_and_fails_only_in_strict(tmp_path: Path) -> None:
    source = _flow_with_steps(
        '[[steps]]\nid = "a"\nkind = "run"\nagent = "worker"\nprompt = "A"\n'
    ).replace('backend = "fake"', 'backend = "custom-plugin"')
    path = _write(tmp_path, "flow.toml", source)
    relaxed = validate_file(path)
    assert relaxed["valid"] is True
    assert relaxed["schema_errors"] == []
    assert relaxed["semantic_errors"] == []
    assert len(relaxed["warnings"]) == 1
    assert "agents.worker.backend 'custom-plugin'" in relaxed["warnings"][0]
    assert relaxed["summary"]["warning_count"] == 1
    strict = validate_file(path, strict=True)
    assert strict["valid"] is False
    assert strict["strict"] is True
    assert strict["warnings"] == relaxed["warnings"]


def test_worktree_on_readonly_agent_warns(tmp_path: Path) -> None:
    source = VALID_FLOW.replace(
        '[agents.worker]\nbackend = "fake"\n',
        '[agents.worker]\nbackend = "fake"\nrole = "readonly"\nworktree = true\n',
    )
    report = validate_file(_write(tmp_path, "flow.toml", source), strict=True)
    assert report["valid"] is False
    assert report["schema_errors"] == []
    assert report["warnings"] == [
        "agents.worker: worktree = true has no effect because the agent role is readonly"
    ]


def test_enforce_verify_without_commands_warns(tmp_path: Path) -> None:
    source = VALID_FLOW.replace(
        '[agents.worker]\nbackend = "fake"\n', '[agents.worker]\nbackend = "fake"\nenforce_verify = true\n'
    )
    report = validate_file(_write(tmp_path, "flow.toml", source))
    assert report["valid"] is True
    assert report["warnings"] == [
        "agents.worker: enforce_verify = true without verify_cmds does nothing"
    ]


def test_cycle_without_reviewer_warns(tmp_path: Path) -> None:
    source = _flow_with_steps('[[steps]]\nid = "fix"\nkind = "cycle"\nagent = "worker"\nprompt = "Fix"\n')
    report = validate_file(_write(tmp_path, "flow.toml", source))
    assert report["valid"] is True
    assert report["warnings"] == [
        "steps.fix: cycle step declares no reviewer, so the worker model reviews its own output"
    ]


def test_cycle_with_reviewers_does_not_warn(tmp_path: Path) -> None:
    source = _flow_with_steps(
        '[[steps]]\nid = "fix"\nkind = "cycle"\nagent = "worker"\nreviewers = ["worker"]\nprompt = "Fix"\n'
    )
    report = validate_file(_write(tmp_path, "flow.toml", source))
    assert report["valid"] is True
    assert report["schema_errors"] == []
    assert report["warnings"] == []


def test_profile_referenced_flow_validates_and_missing_profile_is_semantic_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAYPASS_CONFIG", str(_write(tmp_path, "global.toml", "")))
    _write(tmp_path, ".relaypass.toml", VALID_CONFIG)
    source = _flow_with_steps(
        '[[steps]]\nid = "a"\nkind = "run"\nagent = "worker"\nprompt = "A"\n'
    ).replace('[agents.worker]\nbackend = "fake"\n', '[agents.worker]\nprofile = "quick"\n')

    report = validate_file(_write(tmp_path, "flow.toml", source))
    assert report["valid"] is True, report
    assert report["schema_errors"] == []
    assert report["semantic_errors"] == []

    missing = validate_file(
        _write(tmp_path, "flow-missing.toml", source.replace('profile = "quick"', 'profile = "ghost"'))
    )
    assert missing["valid"] is False
    assert missing["schema_errors"] == []
    assert any("ghost" in error for error in missing["semantic_errors"]), missing


def test_agent_without_backend_or_profile_fails_schema_and_semantic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAYPASS_CONFIG", str(_write(tmp_path, "global.toml", "")))
    source = (
        '[agents.worker]\nmodel = "m"\n\n'
        '[[steps]]\nid = "a"\nkind = "run"\nagent = "worker"\nprompt = "A"\n'
    )
    report = validate_file(_write(tmp_path, "flow.toml", source))
    assert report["valid"] is False
    assert any("anyOf" in error for error in report["schema_errors"]), report
    assert any("backend is required" in error for error in report["semantic_errors"]), report


def test_config_backend_and_profile_worktree_warnings(tmp_path: Path) -> None:
    plugin_backends = """
[defaults]
backend = "plugin-main"
reviewer_backend = "FAKE"

[profiles.quick]
backend = "fake"
reviewer_backend = "plugin-review"
"""
    report = validate_file(_write(tmp_path, "relaypass.toml", plugin_backends))
    assert report["valid"] is True
    assert report["warnings"] == [
        "[defaults].backend 'plugin-main' is not a built-in backend; it must be provided by an adapter plugin",
        "[profiles.quick].reviewer_backend 'plugin-review' is not a built-in backend; "
        "it must be provided by an adapter plugin",
    ]
    assert validate_file(tmp_path / "relaypass.toml", strict=True)["valid"] is False

    readonly = """
[defaults]
backend = "fake"

[profiles.audit]
worktree = true
role = "readonly"
"""
    report = validate_file(_write(tmp_path, "relaypass.toml", readonly))
    assert report["valid"] is False
    assert any("unknown property 'role'" in error for error in report["schema_errors"])
    assert report["warnings"] == [
        "[profiles.audit]: worktree = true has no effect because the profile role is readonly"
    ]


def test_job_rounds_metadata_warnings(tmp_path: Path) -> None:
    consistent = validate_file(_write(tmp_path, "job.json", json.dumps({**VALID_JOB, "rounds_count": 0})))
    assert consistent["valid"] is True
    assert consistent["warnings"] == []
    mismatched = validate_file(_write(tmp_path, "mismatch.json", json.dumps({**VALID_JOB, "rounds_count": 2})))
    assert mismatched["valid"] is True
    assert mismatched["warnings"] == ["rounds_count is 2 but the job records 0 rounds"]
    accepted = validate_file(_write(tmp_path, "accepted.json", json.dumps({**VALID_JOB, "state": "accepted"})))
    assert accepted["warnings"] == ["state is 'accepted' but the job records no rounds"]
    assert validate_file(tmp_path / "accepted.json", strict=True)["valid"] is False


# --------------------------------------------------------------------------- security and error cases


def test_nonexistent_or_non_regular_file_is_rejected(tmp_path: Path) -> None:
    directory = tmp_path / "directory.toml"
    directory.mkdir()
    for path in (tmp_path / "missing.toml", directory):
        with pytest.raises(RelayError) as caught:
            validate_file(path)
        assert caught.value.code == "file_not_found"


def test_invalid_target_and_unknown_extension_are_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, "notes.txt", "hello")
    with pytest.raises(RelayError) as caught:
        validate_file(path)
    assert caught.value.code == "invalid_args"
    assert "explicit target" in caught.value.message
    with pytest.raises(RelayError) as caught:
        validate_file(path, target="schema")
    assert caught.value.code == "invalid_args"


def test_unknown_target_is_rejected_for_existing_valid_file(tmp_path: Path) -> None:
    path = _write(tmp_path, "relaypass.toml", VALID_CONFIG)
    with pytest.raises(RelayError) as caught:
        validate_file(path, target="profile")
    assert caught.value.code == "invalid_args"
    job_path = tmp_path / "job.json"
    job_path.write_text(json.dumps(VALID_JOB), encoding="utf-8")
    assert validate_file(job_path, target=" Job ")["valid"] is True


def test_symlinked_file_is_rejected(tmp_path: Path) -> None:
    real = _write(tmp_path, "real.toml", VALID_FLOW)
    linked = tmp_path / "linked.toml"
    try:
        linked.symlink_to(real)
    except OSError:
        pytest.skip("File symlinks are unavailable on this platform")
    with pytest.raises(RelayError) as caught:
        validate_file(linked)
    assert caught.value.code == "unsafe_path"
    assert validate_file(real)["valid"] is True


# --------------------------------------------------------------------------- flow graph


def test_graph_linear_chain() -> None:
    source = _flow_with_steps(
        '[[steps]]\nid = "a"\nkind = "run"\nagent = "worker"\nprompt = "A"\n\n'
        '[[steps]]\nid = "b"\nkind = "run"\nagent = "worker"\nprompt = "B"\ndepends_on = ["a"]\n\n'
        '[[steps]]\nid = "c"\nkind = "run"\nagent = "worker"\nprompt = "C"\ndepends_on = ["b"]\n'
    )
    graph = build_flow_graph(_spec(source))
    assert graph["layers"] == [["a"], ["b"], ["c"]]
    assert graph["has_parallel_layers"] is False
    assert graph["edge_count"] == 2
    assert graph["flow_id"] == "sem"
    assert graph["edges"] == [{"from": "a", "to": "b"}, {"from": "b", "to": "c"}]
    assert graph["nodes"][1] == {
        "id": "b", "kind": "run", "layer": 1, "depends_on": ["a"], "agent": "worker",
        "reviewer": None, "agents": [], "synthesizer": None, "label": "run: worker",
    }


def test_graph_diamond_fan_out_fan_in() -> None:
    source = _flow_with_steps(
        '[[steps]]\nid = "spec"\nkind = "run"\nagent = "worker"\nprompt = "S"\n\n'
        '[[steps]]\nid = "left"\nkind = "run"\nagent = "worker"\nprompt = "L"\ndepends_on = ["spec"]\n\n'
        '[[steps]]\nid = "right"\nkind = "run"\nagent = "worker"\nprompt = "R"\ndepends_on = ["spec"]\n\n'
        '[[steps]]\nid = "merge"\nkind = "synthesize"\nagents = ["worker", "worker"]\n'
        'synthesizer = "worker"\nprompt = "M"\ndepends_on = ["left", "right"]\n'
    )
    graph = build_flow_graph(_spec(source))
    assert graph["layers"] == [["spec"], ["left", "right"], ["merge"]]
    assert graph["has_parallel_layers"] is True
    assert graph["edge_count"] == 4
    merge = graph["nodes"][-1]
    assert merge["label"] == "synthesize: worker, worker -> worker"
    assert merge["agents"] == ["worker", "worker"]
    assert merge["synthesizer"] == "worker"


def test_graph_multi_root_dag_preserves_declaration_order() -> None:
    source = _flow_with_steps(
        '[[steps]]\nid = "zeta"\nkind = "run"\nagent = "worker"\nprompt = "Z"\n\n'
        '[[steps]]\nid = "alpha"\nkind = "run"\nagent = "worker"\nprompt = "A"\n\n'
        '[[steps]]\nid = "join"\nkind = "cycle"\nagent = "worker"\nprompt = "J"\ndepends_on = ["zeta", "alpha"]\n'
    )
    graph = build_flow_graph(_spec(source))
    assert graph["layers"] == [["zeta", "alpha"], ["join"]]
    assert [node["layer"] for node in graph["nodes"]] == [0, 0, 1]
    assert graph["has_parallel_layers"] is True
    assert graph["nodes"][-1]["label"] == "cycle: worker (self-review)"


def test_graph_example_flow_pipeline() -> None:
    spec = _spec((ROOT / "examples" / "flow_pipeline.toml").read_text(encoding="utf-8"))
    graph = build_flow_graph(spec)
    assert graph["flow_id"] == "feature-audit"
    assert graph["layers"] == [["architecture", "risks"], ["report"]]
    assert graph["step_count"] == 3
    assert graph["edge_count"] == 2
    assert graph["layer_count"] == 2
    assert graph["has_parallel_layers"] is True
    assert graph["nodes"][0]["agent"] == "analyst"
    assert graph["nodes"][2]["label"] == "synthesize: analyst, analyst -> synthesizer"


def test_render_ascii_layout() -> None:
    spec = _spec((ROOT / "examples" / "flow_pipeline.toml").read_text(encoding="utf-8"))
    text = render_flow_graph(spec, fmt="ascii")["content"]
    assert text.isascii()
    assert text == (
        "Flow: feature-audit (3 steps, 2 layers, 2 edges)\n"
        "Layer 0 [parallel]\n"
        "  [architecture] (run: analyst)\n"
        "  [risks] (run: analyst)\n"
        "Layer 1\n"
        "  [report] (synthesize: analyst, analyst -> synthesizer) <- architecture, risks\n"
    )
    unnamed = render_flow_graph(parse_flow_spec({
        "agents": {"worker": {"backend": "fake"}},
        "steps": [{"id": "only", "kind": "run", "agent": "worker", "prompt": "P"}],
    }))
    assert unnamed["content"] == "Flow: (unnamed) (1 steps, 1 layers, 0 edges)\nLayer 0\n  [only] (run: worker)\n"


def test_render_mermaid_is_valid_for_dotted_and_hyphenated_step_ids() -> None:
    source = _flow_with_steps(
        '[[steps]]\nid = "step-1.a"\nkind = "run"\nagent = "worker"\nprompt = "A"\n\n'
        '[[steps]]\nid = "step-2"\nkind = "cycle"\nagent = "worker"\nreviewer = "worker"\n'
        'prompt = "B"\ndepends_on = ["step-1.a"]\n'
    )
    text = render_flow_graph(_spec(source), fmt="Mermaid")["content"]
    lines = text.splitlines()
    assert lines[0] == "flowchart TD"
    assert lines[1] == '    n0["step-1.a (run: worker)"]'
    assert lines[2] == '    n1["step-2 (cycle: worker <- worker)"]'
    assert lines[3] == "    n0 --> n1"
    assert text.endswith("\n")
    for line in lines[1:]:
        assert re.fullmatch(r'    n\d+( --> n\d+|\["[^"]*"\])', line), line


def test_render_json_and_format_normalization() -> None:
    spec = _spec(VALID_FLOW)
    result = render_flow_graph(spec, fmt=" JSON ")
    assert result["format"] == "json"
    assert result["flow_id"] == "demo-flow"
    assert json.loads(result["content"]) == result["graph"] == build_flow_graph(spec)
    assert result["content"].endswith("\n")
    assert GRAPH_FORMATS == ("ascii", "mermaid", "json")
    assert render_flow_graph(spec)["format"] == "ascii"
    assert render_flow_graph(spec, fmt="Mermaid")["format"] == "mermaid"


def test_render_rejects_unknown_format() -> None:
    spec = _spec(VALID_FLOW)
    with pytest.raises(RelayError) as caught:
        render_flow_graph(spec, fmt="svg")
    assert caught.value.code == "invalid_args"
