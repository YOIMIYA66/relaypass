"""Offline unit and contract tests for the OpenCode and Gemini headless adapters."""

from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path

import pytest

from relaypass.adapters import gemini as gemini_mod
from relaypass.adapters import opencode as opencode_mod
from relaypass.adapters.gemini import GeminiAdapter, parse_gemini_jsonl
from relaypass.adapters.opencode import OpenCodeAdapter, parse_opencode_jsonl
from relaypass.core import RelayError
from relaypass.process import RunOutput

CASES = ((opencode_mod, OpenCodeAdapter()), (gemini_mod, GeminiAdapter()))


def _jsonl(*events: dict) -> str:
    return "\n".join(json.dumps(event) for event in events)


def _success(module, sid: str = "session-1", text: str = "done") -> str:
    if module is opencode_mod:
        return _jsonl(
            {"type": "init", "sessionID": sid},
            {"type": "text", "part": {"text": text}},
        )
    return _jsonl(
        {"type": "init", "session_id": sid, "model": "native-model"},
        {"type": "message", "role": "assistant", "content": text},
        {"type": "result", "status": "success", "stats": {}},
    )


def _invoke(module, adapter, tmp_path, monkeypatch, stdout=None, **overrides):
    captured = {}
    run_options = {
        "exit_code": overrides.get("exit_code", 0),
        "stderr": overrides.get("stderr", ""),
        "timed_out": overrides.get("timed_out", False),
    }

    def fake_run_cli(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return RunOutput(
            stdout=stdout if stdout is not None else _success(module), duration_ms=7, **run_options
        )

    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.CMD")
    monkeypatch.setattr(module, "run_cli", fake_run_cli)
    options = {
        "prompt": "inspect this",
        "cwd": tmp_path,
        "role": "worker",
        "model": "default",
        "effort": None,
        "resume_session_id": None,
        "round_dir": tmp_path / "round",
        "timeout": 30,
    }
    for key in ("exit_code", "stderr", "timed_out"):
        overrides.pop(key, None)
    options.update(overrides)
    return adapter.run_round(**options), captured


@pytest.mark.parametrize("module,adapter", CASES)
def test_missing_binary_and_probe_failure(module, adapter, monkeypatch):
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    with pytest.raises(RelayError) as exc:
        module._resolve_binary()
    assert exc.value.code == f"{adapter.name}_missing"
    assert adapter.probe()["available"] is False

    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.CMD")
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 2, "", "bad"))
    result = adapter.probe()
    assert result["available"] is False
    assert result["backend"] == adapter.name
    assert result["binary"] == "backend.CMD"


@pytest.mark.parametrize("module,adapter", CASES)
def test_probe_success_checks_version_and_help(module, adapter, monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[1:] == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, "1.2.3\n", "")
        help_text = " ".join(f"--{flag}" for flag in module.REQUIRED_FLAGS)
        return subprocess.CompletedProcess(argv, 0, help_text, "")

    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.CMD")
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    result = adapter.probe()
    assert result == {
        "backend": adapter.name, "available": True, "binary": "backend.CMD",
        "version": "1.2.3", "supports_resume": True, "missing_flags": [],
    }
    expected_help = ["run", "--help"] if module is opencode_mod else ["--help"]
    assert calls[1][0][1:] == expected_help
    assert all(call[1]["timeout"] == 30 for call in calls)
    assert all(call[1]["stdin"] is subprocess.DEVNULL for call in calls)


@pytest.mark.parametrize("module,adapter", CASES)
def test_probe_help_failure_does_not_hide_working_binary(module, adapter, monkeypatch):
    def fake_run(argv, **kwargs):
        if argv[1:] == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, "1", "")
        raise OSError("help unavailable")

    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.CMD")
    monkeypatch.setattr(module.subprocess, "run", fake_run)
    result = adapter.probe()
    assert result["available"] is True
    assert "help unavailable" in result["help_error"]


@pytest.mark.parametrize("module,adapter", CASES)
@pytest.mark.parametrize("model,expected", [(None, "default"), (" default ", "default"), (" custom/model ", "custom/model")])
def test_resolve_model_default_and_opaque(module, adapter, model, expected):
    assert adapter.resolve_model(model, None, role="worker") == (expected, None)


@pytest.mark.parametrize("module,adapter", CASES)
@pytest.mark.parametrize("model", ["", "   ", "--flag", "bad\nmodel", "bad\n", "bad\x00model"])
def test_resolve_model_rejects_unsafe_values(module, adapter, model):
    with pytest.raises(RelayError) as exc:
        adapter.resolve_model(model, None, role="worker")
    assert exc.value.code == f"{adapter.name}_invalid_model"


@pytest.mark.parametrize("module,adapter", CASES)
def test_resolve_model_rejects_effort_and_unknown_role(module, adapter):
    with pytest.raises(RelayError) as effort_exc:
        adapter.resolve_model("custom", "high", role="worker")
    assert effort_exc.value.code == f"{adapter.name}_unsupported_effort"
    with pytest.raises(RelayError) as role_exc:
        adapter.resolve_model(None, None, role="unknown")
    assert role_exc.value.code == f"{adapter.name}_invalid_role"


@pytest.mark.parametrize("module,adapter", CASES)
@pytest.mark.parametrize("role", ["worker", "reviewer", "readonly"])
def test_run_round_command_environment_and_artifacts(module, adapter, role, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ambient")
    monkeypatch.setenv("OPENCODE_PERMISSION", "ambient")
    monkeypatch.setenv("GEMINI_SESSION_ID", "ambient")
    result, captured = _invoke(module, adapter, tmp_path, monkeypatch, role=role, model=" custom ")
    argv = captured["argv"]
    assert captured["stdin_text"] == "inspect this"
    assert captured["env"]["OPENAI_API_KEY"] == "openai-key"
    assert captured["env"]["GEMINI_API_KEY"] == "gemini-key"
    assert argv[argv.index("--model") + 1] == "custom"
    if module is opencode_mod:
        assert argv[:4] == ["backend.CMD", "run", "--format", "json"]
        permission = json.loads(captured["env"]["OPENCODE_PERMISSION"])
        expected = {"edit": "deny", "bash": "deny"}
        if role == "worker":
            expected = {"edit": "allow", "bash": {"*": "allow", "git push*": "deny", "git * push*": "deny"}}
        assert permission == expected
        assert "OPENCODE_SESSION_ID" not in captured["env"]
    else:
        assert argv[:3] == ["backend.CMD", "--output-format", "stream-json"]
        assert argv[argv.index("--approval-mode") + 1] == ("auto_edit" if role == "worker" else "plan")
        assert argv[-2:] == ["-p", ""]
        assert "GEMINI_SESSION_ID" not in captured["env"]
    assert result.native_session_id == "session-1"
    assert (tmp_path / "round" / "prompt.txt").read_text(encoding="utf-8") == "inspect this"
    assert captured["stdout_path"] == tmp_path / "round" / "stdout.jsonl"
    assert captured["stderr_path"] == tmp_path / "round" / "stderr.log"


@pytest.mark.parametrize("module,adapter", CASES)
def test_environment_scrubbing_preserves_provider_credentials(module, adapter, monkeypatch):
    for name in module.STRIP_ENV_VARS:
        monkeypatch.setenv(name, "inherited")
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.setenv(name, name)
    env = module._clean_env()
    assert not set(module.STRIP_ENV_VARS) & env.keys()
    assert all(env[name] == name for name in (
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_CLOUD_PROJECT"
    ))


@pytest.mark.parametrize("module,adapter", CASES)
def test_resume_flag_and_invalid_resume_fail_fast(module, adapter, tmp_path, monkeypatch):
    argv = adapter.build_argv(
        binary="backend.CMD", role="worker", model="default", effort=None, resume_session_id="prior-1"
    )
    flag = "--session" if module is opencode_mod else "--resume"
    assert argv[argv.index(flag) + 1] == "prior-1"
    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.CMD")
    monkeypatch.setattr(module, "run_cli", lambda *a, **kw: pytest.fail("subprocess must not spawn"))
    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="x", cwd=tmp_path, role="worker", model="default", effort=None,
            resume_session_id="../unsafe", round_dir=tmp_path / "round", timeout=1,
        )
    assert exc.value.code == f"{adapter.name}_invalid_session_id"
    assert exc.value.details == {"native_session_id": None, "resumable": False}


@pytest.mark.parametrize("module,adapter", CASES)
def test_resume_mismatch_is_rejected(module, adapter, tmp_path, monkeypatch):
    if module is opencode_mod:
        early = {"type": "init", "sessionID": "actual-1"}
    else:
        early = {"type": "init", "session_id": "actual-1"}
    stdout = json.dumps(early) + "\n" + _success(module, "expected-1")
    with pytest.raises(RelayError) as exc:
        _invoke(module, adapter, tmp_path, monkeypatch, stdout=stdout, resume_session_id="expected-1")
    assert exc.value.code == f"{adapter.name}_session_mismatch"
    assert exc.value.details == {"native_session_id": None, "resumable": False}


@pytest.mark.parametrize("module,adapter", CASES)
def test_uninitialized_stream_never_exposes_session(module, adapter, tmp_path, monkeypatch):
    event_type = "text" if module is opencode_mod else "future_event"
    result, _ = _invoke(
        module, adapter, tmp_path, monkeypatch,
        stdout=json.dumps({"type": event_type, "session_id": "unconfirmed", "text": "partial"}),
    )
    assert result.native_session_id is None
    assert any("no recognized session event" in warning for warning in result.warnings)


def test_opencode_stream_assembly_metadata_and_malformed_lines():
    stdout = "not-json\n" + _jsonl(
        {"type": "step_start", "part": {"sessionID": "oc-1"}},
        {"type": "text", "part": {"text": "Hello "}},
        {"type": "text", "part": {"text": "world"}},
        {"type": "message", "role": "assistant", "delta": {"content": "!"}},
        {"type": "step_finish", "part": {"tokens": {"input": 3, "bad": True}, "cost": False}},
        {"type": "result", "result": "Final", "usage": {"output": 2, "ignored": False}, "cost_usd": 0.25},
    )
    parsed = parse_opencode_jsonl(stdout)
    assert parsed["session_id"] == "oc-1"
    assert parsed["response_text"] == "Final"
    assert parsed["usage"] == {"input": 3, "output": 2}
    assert parsed["cost_usd"] == 0.25
    assert parsed["num_turns"] == 1
    assert parsed["warnings"] == ["Ignored 1 malformed JSONL line(s)."]
    chunks = _jsonl(
        {"type": "text", "text": "A"},
        {"type": "text", "text": "B"},
        {"type": "assistant", "content": [{"text": "C"}, {"text": "D"}]},
    )
    assert parse_opencode_jsonl(chunks)["response_text"] == "AB\nCD"


def test_gemini_stream_assembly_ignores_user_and_tool_text():
    stdout = "malformed\n" + _jsonl(
        {"type": "init", "session_id": "gem-1", "model": "native-a"},
        {"type": "message", "role": "user", "content": "ignore me"},
        {"type": "message", "role": "assistant", "content": "Hello ", "delta": True},
        {"type": "message", "role": "assistant", "content": "world", "delta": True},
        {"type": "tool_use", "name": "read", "content": "not assistant text"},
        {"type": "tool_result", "tool_use_id": "tool-1", "content": "also ignored"},
        {"type": "result", "status": "success", "stats": {
            "duration_ms": 12, "cost": True, "num_turns": False,
            "models": {"native-b": {"input_tokens": 4, "bad": True}},
        }},
    )
    parsed = parse_gemini_jsonl(stdout)
    assert parsed["response_text"] == "Hello world"
    assert parsed["tool_count"] == 2
    assert parsed["stats"] == {"duration_ms": 12, "models": {"native-b": {"input_tokens": 4}}}
    assert parsed["cost_usd"] is None and parsed["num_turns"] is None
    assert parsed["native_model_keys"] == ["native-a", "native-b"]
    assert parsed["warnings"] == ["Ignored 1 malformed JSONL line(s)."]
    full = _jsonl(
        {"type": "message", "role": "assistant", "content": "first"},
        {"type": "message", "role": "assistant", "content": [{"text": "second"}]},
    )
    assert parse_gemini_jsonl(full)["response_text"] == "first\nsecond"


@pytest.mark.parametrize("module,adapter", CASES)
@pytest.mark.parametrize("exit_code", [0, 9])
def test_error_events_and_nonzero_exits_fail_with_safe_session(module, adapter, exit_code, tmp_path, monkeypatch):
    event = {"type": "error", "message": "upstream failed"}
    stdout = _success(module) + "\n" + json.dumps(event)
    with pytest.raises(RelayError) as exc:
        _invoke(module, adapter, tmp_path, monkeypatch, stdout=stdout, exit_code=exit_code)
    expected = "nonzero_exit" if exit_code else "error"
    assert exc.value.code == f"{adapter.name}_{expected}"
    assert exc.value.details["native_session_id"] == "session-1"
    assert exc.value.details["resumable"] is True


@pytest.mark.parametrize("module,adapter", CASES)
def test_timeout_gates_resumable_session_on_initialization(module, adapter, tmp_path, monkeypatch):
    stdout = _success(module) if module is opencode_mod else json.dumps({"type": "future", "session_id": "raw"})
    with pytest.raises(RelayError) as exc:
        _invoke(module, adapter, tmp_path, monkeypatch, stdout=stdout, timed_out=True)
    assert exc.value.code == f"{adapter.name}_timeout"
    expected = "session-1" if module is opencode_mod else None
    assert exc.value.details == {"native_session_id": expected, "resumable": bool(expected)}


def test_new_files_respect_ast_size_limits():
    root = Path(__file__).parents[1]
    paths = [root / "relaypass" / "adapters" / "opencode.py", root / "relaypass" / "adapters" / "gemini.py", Path(__file__)]
    for path in paths:
        source = path.read_text(encoding="utf-8")
        assert len(source.splitlines()) <= 400, path
        assert "\r" not in source, path
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.end_lineno - node.lineno + 1 <= 90, (path, node.name)
