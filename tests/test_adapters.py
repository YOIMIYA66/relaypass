"""Unit tests for Qoder, Codex, Claude, and Copilot adapters (offline, mocked subprocess)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from relaypass.adapters import get_adapter
from relaypass.adapters import qoder as qoder_mod
from relaypass.adapters.claude import ClaudeAdapter, parse_claude_json
from relaypass.adapters.codex import CodexAdapter, parse_codex_jsonl
from relaypass.adapters.copilot import CopilotAdapter, parse_copilot_jsonl
from relaypass.core import RelayError
from relaypass.process import RunOutput


def test_qoder_opaque_guard_and_model_resolution(monkeypatch: pytest.MonkeyPatch):
    adapter = qoder_mod.QoderAdapter()
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(
        qoder_mod,
        "_quick_call",
        lambda exe, *args: "MODEL\nAuto\nUltimate\nGLM-5.4\nDeepSeek-Flash\nKimi-K3.1-Pro\nQwen4-Max\n",
    )

    assert adapter.resolve_model(None, None, role="worker") == ("GLM-5.4", "high")
    assert adapter.resolve_model(None, None, role="reviewer") == ("Kimi-K3.1-Pro", "high")
    assert adapter.resolve_model("DeepSeek-Flash", None, role="worker") == ("DeepSeek-Flash", "high")
    assert adapter.resolve_model("Qwen4-Max", None, role="worker") == ("Qwen4-Max", "xhigh")

    with pytest.raises(RelayError) as exc_op:
        adapter.resolve_model("Ultimate", None, role="worker")
    assert exc_op.value.code == "qoder_opaque_model"

    assert adapter.resolve_model("Ultimate", "high", role="worker", allow_opaque=True) == ("Ultimate", "high")

    with pytest.raises(RelayError) as exc_un:
        adapter.resolve_model("NonExistent-Model", None, role="worker")
    assert exc_un.value.code == "qoder_model_unavailable"


def test_qoder_argv_tool_isolation_and_stream_json_parsing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = qoder_mod.QoderAdapter()

    argv_rev = adapter.build_argv(
        binary="qodercli.exe",
        cwd=tmp_path,
        role="reviewer",
        model="Kimi-K3.1-Pro",
        effort="high",
        resume_session_id=None,
    )
    assert "--permission-mode" in argv_rev and "dont_ask" in argv_rev
    assert "--strict-mcp-config" in argv_rev
    dis_idx = argv_rev.index("--disallowed-tools") + 1
    dis_tools = set(argv_rev[dis_idx].split(","))
    assert {"Edit", "Write", "mcp_call", "mcp_get", "mcp_list"}.issubset(dis_tools)

    argv_res = adapter.build_argv(
        binary="qodercli.exe",
        cwd=tmp_path,
        role="worker",
        model="GLM-5.4",
        effort="high",
        resume_session_id="11111111-2222-3333-4444-555555555555",
    )
    assert "--resume" in argv_res
    assert "11111111-2222-3333-4444-555555555555" in argv_res

    sid = "11111111-2222-3333-4444-555555555555"
    sample_stdout = "\n".join([
        json.dumps({
            "type": "system",
            "subtype": "init",
            "session_id": sid,
            "model": "Kimi-K3.1-Pro",
            "permissionMode": "dontAsk",
            "tools": ["Read", "Glob", "Grep", "Bash"],
        }),
        json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": sid,
            "result": "Reviewed.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            "total_credits": 0.42,
            "total_cost_usd": 0.015,
            "num_turns": 2,
            "modelUsage": {"kmodel_latest": {"inputTokens": 100}},
        }),
    ])
    parsed = qoder_mod.parse_stream_json(sample_stdout)
    assert parsed["session_id"] == sid
    assert parsed["credits"] == 0.42
    assert parsed["model_usage_keys"] == ["kmodel_latest"]

    # Non-empty permission_denials surfaces a transparent warning without failing a clean run
    denied_stdout = sample_stdout.replace(
        '"num_turns": 2',
        '"num_turns": 2, "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "echo hi"}}]',
    )
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(qoder_mod, "_find_transcript", lambda s: None)
    monkeypatch.setattr(
        qoder_mod,
        "run_cli",
        lambda *a, **kw: RunOutput(exit_code=0, stdout=denied_stdout, stderr="", duration_ms=50),
    )
    res_denied = adapter.run_round(
        prompt="review",
        cwd=tmp_path,
        role="reviewer",
        model="Kimi-K3.1-Pro",
        effort="high",
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=60,
    )
    assert any("denied 1 tool call(s)" in w for w in res_denied.warnings)

    # Tool-leak guard fails closed if disallowed tool appears in init.tools
    leaked_stdout = sample_stdout.replace('"Bash"]', '"Bash", "Edit"]')
    monkeypatch.setattr(
        qoder_mod,
        "run_cli",
        lambda *a, **kw: RunOutput(exit_code=0, stdout=leaked_stdout, stderr="", duration_ms=50),
    )
    with pytest.raises(RelayError) as exc_leak:
        adapter.run_round(
            prompt="review",
            cwd=tmp_path,
            role="reviewer",
            model="Kimi-K3.1-Pro",
            effort="high",
            resume_session_id=None,
            round_dir=tmp_path,
            timeout=60,
        )
    assert exc_leak.value.code == "qoder_tool_leak"


def test_codex_claude_copilot_argv_and_parsers(tmp_path: Path):
    codex = CodexAdapter()
    c_fresh = codex.build_argv(
        binary="codex.CMD",
        cwd=tmp_path,
        role="worker",
        model="o3",
        effort="high",
        resume_session_id=None,
        last_message_path=tmp_path / "last.md",
    )
    assert c_fresh[:3] == ["codex.CMD", "exec", "--json"]
    assert "-s" in c_fresh and "workspace-write" in c_fresh
    assert c_fresh[-1] == "-"

    c_resume = codex.build_argv(
        binary="codex.CMD",
        cwd=tmp_path,
        role="reviewer",
        model="default",
        effort=None,
        resume_session_id="thr_123",
    )
    assert c_resume[:4] == ["codex.CMD", "exec", "resume", "--json"]
    assert c_resume[-2:] == ["thr_123", "-"]

    cp = parse_codex_jsonl(
        json.dumps({"type": "thread.started", "thread_id": "thr_99"})
        + "\n"
        + json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Done.\nRELAY_STATUS: DONE"}})
    )
    assert cp["session_id"] == "thr_99"
    assert "RELAY_STATUS: DONE" in cp["response_text"]

    claude = ClaudeAdapter()
    cl_argv = claude.build_argv(
        binary="claude.CMD",
        role="reviewer",
        model="default",
        effort="high",
        resume_session_id="sess-abc",
    )
    assert "--permission-mode" in cl_argv and "dontAsk" in cl_argv
    assert "--disallowed-tools" in cl_argv and "Edit,Write" in cl_argv
    assert "--resume" in cl_argv and "sess-abc" in cl_argv

    clp = parse_claude_json(
        json.dumps({"session_id": "sess-1", "result": "PASS", "is_error": False, "total_cost_usd": 0.02, "num_turns": 1})
    )
    assert clp["session_id"] == "sess-1"
    assert clp["cost_usd"] == 0.02

    cop = CopilotAdapter()
    cop_argv = cop.build_argv(
        binary="copilot.CMD",
        role="reviewer",
        model="gpt-5",
        effort="high",
        resume_session_id="cop-77",
    )
    assert "--deny-tool" in cop_argv and "write" in cop_argv
    assert "--resume=cop-77" in cop_argv

    cop_p = parse_copilot_jsonl(
        json.dumps({"type": "session.start", "sessionId": "cop-77"})
        + "\n"
        + json.dumps({"type": "assistant.message", "data": {"content": "REVIEW_VERDICT: PASS"}})
    )
    assert cop_p["session_id"] == "cop-77"
    assert cop_p["response_text"] == "REVIEW_VERDICT: PASS"

    with pytest.raises(RelayError) as exc_unk:
        get_adapter("does-not-exist")
    assert exc_unk.value.code == "unknown_backend"


def test_qoder_probe_isolates_quick_call_failures(monkeypatch: pytest.MonkeyPatch):
    from relaypass.runner import probe_backends

    adapter = qoder_mod.QoderAdapter()
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    help_txt = " ".join(f"--{flag}" for flag in qoder_mod.REQUIRED_FLAGS)

    for failing_arg in ("--version", "--help", "--list-models"):
        def flaky(exe, *args, _failing=failing_arg):
            if args == (_failing,):
                raise RelayError("qoder_probe_failed", f"qodercli {_failing} exited 1: boom")
            if args == ("--version",):
                return "1.1.103"
            if args == ("--help",):
                return help_txt
            return "MODEL\nGLM-5.4\n"

        monkeypatch.setattr(qoder_mod, "_quick_call", flaky)
        res = adapter.probe()
        assert res["backend"] == "qoder"
        assert res["available"] is False
        assert res["binary"] == "qodercli.exe"
        assert "boom" in res["error"]

        # One failing sub-invocation must not crash probing of other backends.
        out = probe_backends(["qoder", "fake"])
        assert out["backends"]["qoder"]["available"] is False
        assert out["backends"]["fake"]["available"] is True


@pytest.mark.parametrize("tools_field", [{}, {"tools": []}])
def test_qoder_run_round_warns_when_init_omits_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tools_field: dict
):
    adapter = qoder_mod.QoderAdapter()
    sid = "11111111-2222-3333-4444-555555555555"
    init_event = {
        "type": "system",
        "subtype": "init",
        "session_id": sid,
        "model": "Kimi-K3.1-Pro",
        "permissionMode": "dontAsk",
        **tools_field,
    }
    stdout = "\n".join([
        json.dumps(init_event),
        json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": sid,
            "result": "Reviewed.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: ok",
            "modelUsage": {"kmodel_latest": {"inputTokens": 10}},
        }),
    ])
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(qoder_mod, "_find_transcript", lambda s: None)
    monkeypatch.setattr(
        qoder_mod,
        "run_cli",
        lambda *a, **kw: RunOutput(exit_code=0, stdout=stdout, stderr="", duration_ms=50),
    )
    res = adapter.run_round(
        prompt="review",
        cwd=tmp_path,
        role="reviewer",
        model="Kimi-K3.1-Pro",
        effort=None,
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=60,
    )
    assert any("omitted tools list" in w for w in res.warnings)
