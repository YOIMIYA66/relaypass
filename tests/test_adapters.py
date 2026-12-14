"""Unit tests for Agy, Qoder, Codex, Claude, and Copilot adapters (offline, mocked subprocess)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from relaypass.adapters import get_adapter
from relaypass.adapters import agy as agy_mod
from relaypass.adapters import base as base_mod
from relaypass.adapters import claude as claude_mod
from relaypass.adapters import codex as codex_mod
from relaypass.adapters import copilot as copilot_mod
from relaypass.adapters import qoder as qoder_mod
from relaypass.adapters.agy import AgyAdapter, parse_agy_output
from relaypass.adapters.claude import ClaudeAdapter, parse_claude_json
from relaypass.adapters.codex import CodexAdapter, parse_codex_jsonl
from relaypass.adapters.copilot import CopilotAdapter, parse_copilot_jsonl
from relaypass.core import RelayError
from relaypass.process import RunOutput, run_cli


def test_qoder_opaque_guard_and_model_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = qoder_mod.QoderAdapter()
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(
        qoder_mod,
        "_quick_call",
        lambda exe, *args: "MODEL\nAuto\nUltimate\nConcrete-Model\nOther-Model\n",
    )

    with pytest.raises(RelayError) as exc_required:
        adapter.resolve_model(None, None, role="worker")
    assert exc_required.value.code == "qoder_model_required"

    assert adapter.resolve_model(None, "custom", role="worker", allow_opaque=True) == ("default", "custom")
    assert adapter.resolve_model("Concrete-Model", None, role="worker") == ("Concrete-Model", None)
    assert adapter.resolve_model("Other-Model", "custom", role="reviewer") == ("Other-Model", "custom")

    argv = adapter.build_argv(
        binary="qodercli.exe",
        cwd=tmp_path,
        role="worker",
        model="default",
        effort=None,
        resume_session_id=None,
    )
    assert "--model" not in argv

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
    denied = cl_argv[cl_argv.index("--disallowed-tools") + 1].split(",")
    assert {"Edit", "Write", *claude_mod.GIT_PUSH_DENIALS}.issubset(denied)
    assert cl_argv[cl_argv.index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in cl_argv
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
    assert "shell(git reset)" in cop_argv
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

    monkeypatch.setattr(
        qoder_mod,
        "_quick_call",
        lambda exe, *args: help_txt if args == ("--help",) else "MODEL\nConcrete-Model\n",
    )
    probed = adapter.probe()
    assert probed["available"] is True
    assert "recommended" not in probed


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


def test_qoder_build_argv_optional_token_and_retry_flags(tmp_path: Path):
    adapter = qoder_mod.QoderAdapter()
    base = dict(
        binary="qodercli.exe",
        cwd=tmp_path,
        role="worker",
        model="GLM-5.4",
        effort="high",
        resume_session_id=None,
    )
    argv_none = adapter.build_argv(**base)
    assert "--max-output-tokens" not in argv_none
    assert "--max-model-request-retries" not in argv_none

    argv_set = adapter.build_argv(**base, max_output_tokens=8192, max_model_request_retries=0)
    assert argv_set[argv_set.index("--max-output-tokens") + 1] == "8192"
    assert argv_set[argv_set.index("--max-model-request-retries") + 1] == "0"


def _worker_success_stdout(sid: str, result_text: str = "Done.\nRELAY_STATUS: DONE") -> str:
    return "\n".join([
        json.dumps({
            "type": "system",
            "subtype": "init",
            "session_id": sid,
            "model": "GLM-5.4",
            "permissionMode": "dontAsk",
            "tools": ["Read", "Glob", "Grep", "Edit", "Write", "Bash"],
        }),
        json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": sid,
            "result": result_text,
            "modelUsage": {"gmodel_latest": {"inputTokens": 10}},
        }),
    ])


def test_qoder_run_round_forwards_optional_flags_to_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = qoder_mod.QoderAdapter()
    sid = "11111111-2222-3333-4444-555555555555"
    captured: dict = {}

    def fake_run_cli(argv, **kw):
        captured["argv"] = argv
        return RunOutput(exit_code=0, stdout=_worker_success_stdout(sid), stderr="", duration_ms=5)

    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(qoder_mod, "_find_transcript", lambda s: None)
    monkeypatch.setattr(qoder_mod, "run_cli", fake_run_cli)
    adapter.run_round(
        prompt="edit",
        cwd=tmp_path,
        role="worker",
        model="GLM-5.4",
        effort="high",
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=60,
        max_output_tokens=4096,
        max_model_request_retries=2,
    )
    argv = captured["argv"]
    assert argv[argv.index("--max-output-tokens") + 1] == "4096"
    assert argv[argv.index("--max-model-request-retries") + 1] == "2"


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize("text_in_stderr", [False, True])
def test_qoder_run_round_classifies_output_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int, text_in_stderr: bool
):
    adapter = qoder_mod.QoderAdapter()
    sid = "11111111-2222-3333-4444-555555555555"
    trunc_msg = "Conflicting finish_reason: max_tokens then tool_use"
    stdout = "\n".join([
        json.dumps({
            "type": "system",
            "subtype": "init",
            "session_id": sid,
            "model": "GLM-5.4",
            "permissionMode": "dontAsk",
            "tools": ["Read", "Glob", "Grep", "Edit", "Write", "Bash"],
        }),
        json.dumps({
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "session_id": sid,
            "result": "" if text_in_stderr else trunc_msg,
        }),
    ])
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(
        qoder_mod,
        "run_cli",
        lambda *a, **kw: RunOutput(
            exit_code=exit_code,
            stdout=stdout,
            stderr=trunc_msg if text_in_stderr else "",
            duration_ms=50,
        ),
    )
    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="edit",
            cwd=tmp_path,
            role="worker",
            model="GLM-5.4",
            effort="high",
            resume_session_id=None,
            round_dir=tmp_path,
            timeout=60,
        )
    assert exc.value.code == "qoder_output_truncated"
    assert exc.value.details["native_session_id"] == sid
    assert exc.value.details["resumable"] is True
    assert "--max-output-tokens" in exc.value.message
    assert "cycle --resume-job" in exc.value.message


def test_qoder_nonzero_exit_preserves_native_session_id_details(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = qoder_mod.QoderAdapter()
    sid = "11111111-2222-3333-4444-555555555555"

    def run_with_session(session_id: str) -> RelayError:
        stdout = "\n".join([
            json.dumps({"type": "system", "subtype": "init", "session_id": session_id, "model": "GLM-5.4"}),
            json.dumps({
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "session_id": session_id,
                "result": "upstream request failed",
            }),
        ])
        monkeypatch.setattr(
            qoder_mod,
            "run_cli",
            lambda *a, **kw: RunOutput(exit_code=1, stdout=stdout, stderr="HTTP 500", duration_ms=50),
        )
        with pytest.raises(RelayError) as exc:
            adapter.run_round(
                prompt="edit",
                cwd=tmp_path,
                role="worker",
                model="GLM-5.4",
                effort="high",
                resume_session_id=None,
                round_dir=tmp_path,
                timeout=60,
            )
        return exc.value

    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    err = run_with_session(sid)
    assert err.code == "qoder_nonzero_exit"
    assert err.details["native_session_id"] == sid
    assert err.details["resumable"] is True

    err_bad = run_with_session("not-a-uuid")
    assert err_bad.code == "qoder_nonzero_exit"
    assert err_bad.details["native_session_id"] is None
    assert err_bad.details["resumable"] is False


@pytest.mark.parametrize(
    "module,adapter,stdout,sid,error_code",
    [
        (
            agy_mod,
            AgyAdapter(),
            json.dumps({"event": "init", "conversation_id": "agy-timeout", "init": {"cwd": "."}}),
            "agy-timeout",
            "agy_timeout",
        ),
        (
            qoder_mod,
            qoder_mod.QoderAdapter(),
            json.dumps({
                "type": "system",
                "subtype": "init",
                "session_id": "11111111-2222-3333-4444-555555555555",
            }),
            "11111111-2222-3333-4444-555555555555",
            "qoder_timeout",
        ),
        (
            codex_mod,
            CodexAdapter(),
            json.dumps({"type": "thread.started", "thread_id": "thr-timeout"}),
            "thr-timeout",
            "codex_timeout",
        ),
        (
            claude_mod,
            ClaudeAdapter(),
            json.dumps({"type": "system", "session_id": "claude-timeout"}),
            "claude-timeout",
            "claude_timeout",
        ),
        (
            copilot_mod,
            CopilotAdapter(),
            json.dumps({"type": "session.start", "sessionId": "copilot-timeout"}),
            "copilot-timeout",
            "copilot_timeout",
        ),
    ],
    ids=["agy", "qoder", "codex", "claude", "copilot"],
)
def test_timeout_preserves_native_session_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module,
    adapter,
    stdout: str,
    sid: str,
    error_code: str,
):
    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.CMD")
    monkeypatch.setattr(
        module,
        "run_cli",
        lambda *a, **kw: RunOutput(exit_code=0, stdout=stdout, stderr="", duration_ms=5, timed_out=True),
    )

    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="default",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path,
            timeout=1,
        )

    assert exc.value.code == error_code
    details = exc.value.details
    assert details["native_session_id"] == sid
    assert details["resumable"] is True
    if error_code == "qoder_timeout":
        assert details["assistant_turns"] == 0
        assert details["tool_calls"] == 0
        assert details["last_tool"] is None
        assert details["duration_ms"] == 5
        assert details["stdout_bytes"] == len(stdout.encode("utf-8"))
    else:
        assert details == {"native_session_id": sid, "resumable": True}


@pytest.mark.parametrize(
    "module,adapter,sid,clean_stdout,error_stdout,prefix",
    [
        (
            codex_mod,
            CodexAdapter(),
            "thr-errors",
            "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "thr-errors"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}}),
            ]),
            "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "thr-errors"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}}),
                json.dumps({"type": "turn.failed", "error": {"message": "upstream failed"}}),
            ]),
            "codex",
        ),
        (
            copilot_mod,
            CopilotAdapter(),
            "cop-errors",
            "\n".join([
                json.dumps({"type": "session.start", "sessionId": "cop-errors"}),
                json.dumps({"type": "assistant.message", "data": {"content": "partial"}}),
            ]),
            "\n".join([
                json.dumps({"type": "session.start", "sessionId": "cop-errors"}),
                json.dumps({"type": "assistant.message", "data": {"content": "partial"}}),
                json.dumps({"type": "error", "message": "upstream failed"}),
            ]),
            "copilot",
        ),
    ],
    ids=["codex", "copilot"],
)
def test_codex_copilot_errors_preserve_session_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module,
    adapter,
    sid: str,
    clean_stdout: str,
    error_stdout: str,
    prefix: str,
):
    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.CMD")

    def invoke(stdout: str, *, exit_code: int = 0, resume_session_id: str | None = None) -> RelayError:
        monkeypatch.setattr(
            module,
            "run_cli",
            lambda *a, **kw: RunOutput(exit_code=exit_code, stdout=stdout, stderr="failed", duration_ms=5),
        )
        with pytest.raises(RelayError) as exc:
            adapter.run_round(
                prompt="work",
                cwd=tmp_path,
                role="worker",
                model="default",
                effort=None,
                resume_session_id=resume_session_id,
                round_dir=tmp_path,
                timeout=1,
            )
        return exc.value

    nonzero = invoke(clean_stdout, exit_code=1)
    assert nonzero.code == f"{prefix}_nonzero_exit"
    assert nonzero.details["native_session_id"] == sid
    assert nonzero.details["resumable"] is True

    explicit = invoke(error_stdout)
    assert explicit.code == f"{prefix}_error"
    assert explicit.details == {
        "errors": ["upstream failed"],
        "native_session_id": sid,
        "resumable": True,
    }

    mismatch = invoke(clean_stdout, resume_session_id="expected-session")
    assert mismatch.code == f"{prefix}_session_mismatch"


def test_qoder_malformed_session_skips_transcript_lookup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = qoder_mod.QoderAdapter()
    lookups: list[str] = []
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(qoder_mod, "_find_transcript", lambda sid: lookups.append(sid))
    monkeypatch.setattr(
        qoder_mod,
        "run_cli",
        lambda *a, **kw: RunOutput(
            exit_code=0,
            stdout=_worker_success_stdout("../not-a-uuid"),
            stderr="",
            duration_ms=5,
        ),
    )

    result = adapter.run_round(
        prompt="work",
        cwd=tmp_path,
        role="worker",
        model="GLM-5.4",
        effort=None,
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=1,
    )

    assert result.native_session_id is None
    assert lookups == []
    assert any("Unexpected or missing Qoder session_id" in warning for warning in result.warnings)


def test_qoder_timeout_rejects_malformed_native_session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = qoder_mod.QoderAdapter()
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(
        qoder_mod,
        "run_cli",
        lambda *a, **kw: RunOutput(
            exit_code=0,
            stdout=json.dumps({"type": "system", "subtype": "init", "session_id": "../not-a-uuid"}),
            stderr="",
            duration_ms=5,
            timed_out=True,
        ),
    )

    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="GLM-5.4",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path,
            timeout=1,
        )

    assert exc.value.code == "qoder_timeout"
    details = exc.value.details
    assert details["native_session_id"] is None
    assert details["resumable"] is False
    assert details["assistant_turns"] == 0
    assert details["tool_calls"] == 0
    assert details["last_tool"] is None
    assert details["duration_ms"] == 5


@pytest.mark.parametrize("exit_code", [0, 1])
def test_qoder_surfaces_result_errors_without_uninitialized_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int
):
    adapter = qoder_mod.QoderAdapter()
    sid = "11111111-2222-3333-4444-555555555555"
    stdout = json.dumps({
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "session_id": sid,
        "result": "",
        "errors": ["HTTP 502", "models.list failed"],
        "error_code": "UPSTREAM_HTTP_502",
        "num_turns": 0,
        "total_credits": True,
        "total_cost_usd": False,
    })
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(
        qoder_mod,
        "run_cli",
        lambda *a, **kw: RunOutput(exit_code=exit_code, stdout=stdout, stderr="", duration_ms=5),
    )

    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="GLM-5.4",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path,
            timeout=1,
        )

    expected_code = "qoder_nonzero_exit" if exit_code else "qoder_result_invalid"
    assert exc.value.code == expected_code
    assert "HTTP 502; models.list failed" in exc.value.message
    assert exc.value.details["parsed"]["errors"] == ["HTTP 502", "models.list failed"]
    assert exc.value.details["parsed"]["error_code"] == "UPSTREAM_HTTP_502"
    assert exc.value.details["parsed"]["credits"] is None
    assert exc.value.details["parsed"]["cost_usd"] is None
    assert exc.value.details["native_session_id"] is None
    assert exc.value.details["resumable"] is False


@pytest.mark.parametrize("resume_session_id", [None, "thread-123"])
def test_codex_effort_is_escaped_as_toml_string(tmp_path: Path, resume_session_id: str | None):
    effort = 'high"\\custom'
    argv = CodexAdapter().build_argv(
        binary="codex",
        cwd=tmp_path,
        role="worker",
        model="default",
        effort=effort,
        resume_session_id=resume_session_id,
    )

    assert f"model_reasoning_effort={json.dumps(effort)}" in argv


def test_copilot_environment_strips_inherited_session(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("COPILOT_SESSION_ID", "inherited-session")
    monkeypatch.setenv("RELAYPASS_TEST_ENV", "preserved")

    env = copilot_mod._clean_env()

    assert "COPILOT_SESSION_ID" not in env
    assert env["RELAYPASS_TEST_ENV"] == "preserved"


def test_agy_parse_models_tsv_handles_noise_fallback_and_duplicates():
    raw = (
        "\x1b[32mmodel-a-high\x1b[0m\tModel A (High)\n"
        "\nMODEL\tDISPLAY NAME\nSLUG  NAME\n"
        "model-b-low  Model B (Low)\n"
        "Fetching available models...\n"
        "model-a-high\tDuplicate ignored\n"
        "model-c\n"
    )

    assert agy_mod._parse_models_tsv(raw) == (
        ["model-a-high", "model-b-low", "model-c"],
        {"model-a-high": "Model A (High)", "model-b-low": "Model B (Low)"},
    )


def test_agy_probe_missing_binary(monkeypatch: pytest.MonkeyPatch):
    def missing(explicit=None):
        raise RelayError("agy_missing", "agy CLI not found")

    monkeypatch.setattr(agy_mod, "_resolve_binary", missing)
    result = AgyAdapter().probe()

    assert result["backend"] == "agy"
    assert result["available"] is False
    assert "not found" in result["error"]


def test_agy_probe_reports_missing_flags_and_uses_go_usage_stderr(monkeypatch: pytest.MonkeyPatch):
    help_flags = [flag for flag in agy_mod.REQUIRED_FLAGS if flag != "settings"]

    def fake_run(argv, **kwargs):
        assert kwargs["stdin"] is subprocess.DEVNULL
        if argv[1:] == ["--version"]:
            return subprocess.CompletedProcess(argv, 0, stdout="agy 1.2.3\n", stderr="")
        if argv[1:] == ["--help"]:
            usage = "Usage of agy:\n" + "\n".join(f"  --{flag} value" for flag in help_flags)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr=usage)
        assert argv[1:] == ["models"]
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout="model-a-high\tModel A (High)\n",
            stderr="Fetching available models...\nmodel-from-stderr\tWrong\n",
        )

    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(agy_mod.subprocess, "run", fake_run)
    result = AgyAdapter().probe(binary="agy.exe")

    assert result["available"] is False
    assert result["missing_flags"] == ["settings"]
    assert result["models"] == ["model-a-high"]
    assert result["model_labels"] == {"model-a-high": "Model A (High)"}
    assert "model-from-stderr" not in result["models"]


def test_agy_probe_isolates_quick_call_failures(monkeypatch: pytest.MonkeyPatch):
    from relaypass.runner import probe_backends

    adapter = AgyAdapter()
    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    help_txt = " ".join(f"--{flag}" for flag in agy_mod.REQUIRED_FLAGS)

    for failing_arg in ("--version", "--help", "models"):
        def flaky(exe, *args, fallback_stderr=False, _failing=failing_arg):
            if args == (_failing,):
                raise RelayError("agy_probe_failed", f"agy {_failing} failed: boom")
            if args == ("--version",):
                return "agy 1.2.3"
            if args == ("--help",):
                return help_txt
            return "model-a-high\tModel A (High)\n"

        monkeypatch.setattr(agy_mod, "_quick_call", flaky)
        result = adapter.probe()
        assert result["available"] is False
        assert result["binary"] == "agy.exe"
        assert "boom" in result["error"]

        probed = probe_backends(["agy", "fake"])
        assert probed["backends"]["agy"]["available"] is False
        assert probed["backends"]["fake"]["available"] is True


def test_agy_probe_success_is_model_neutral(monkeypatch: pytest.MonkeyPatch):
    help_txt = " ".join(f"--{flag}" for flag in agy_mod.REQUIRED_FLAGS)

    def quick_call(exe, *args, fallback_stderr=False):
        if args == ("--version",):
            return "agy 2.0.0"
        if args == ("--help",):
            return help_txt
        assert args == ("models",)
        return "model-a-high\tModel A (High)\nmodel-b-low\tModel B (Low)\n"

    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(agy_mod, "_quick_call", quick_call)
    result = AgyAdapter().probe()

    assert result["available"] is True
    assert result["version"] == "agy 2.0.0"
    assert result["supports_resume"] is True
    assert result["missing_flags"] == []
    assert result["models"] == ["model-a-high", "model-b-low"]
    assert result["model_labels"] == {
        "model-a-high": "Model A (High)",
        "model-b-low": "Model B (Low)",
    }
    assert "recommended" not in result


def _stub_agy_models(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    calls: list[tuple[str, ...]] = []

    def quick_call(exe, *args, fallback_stderr=False):
        calls.append(args)
        assert args == ("models",)
        return "model-a-high\tModel A (High)\nmodel-b-low\tModel B (Low)\n"

    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(agy_mod, "_quick_call", quick_call)
    return calls


@pytest.mark.parametrize("model", [None, "default"])
def test_agy_resolve_model_requires_concrete_model_unless_opaque(
    monkeypatch: pytest.MonkeyPatch, model: str | None
):
    calls = _stub_agy_models(monkeypatch)
    adapter = AgyAdapter()

    with pytest.raises(RelayError) as exc:
        adapter.resolve_model(model, "high", role="worker")
    assert exc.value.code == "agy_model_required"
    assert adapter.resolve_model(model, " high ", role="worker", allow_opaque=True) == ("default", "high")
    assert calls == []


def test_agy_resolve_model_rejects_invalid_effort_before_listing_models(monkeypatch: pytest.MonkeyPatch):
    calls = _stub_agy_models(monkeypatch)

    with pytest.raises(RelayError) as exc:
        AgyAdapter().resolve_model("model-a-high", "turbo", role="worker")

    assert exc.value.code == "agy_invalid_effort"
    assert calls == []


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max", "   "])
def test_agy_resolve_model_accepts_valid_efforts(monkeypatch: pytest.MonkeyPatch, effort: str):
    _stub_agy_models(monkeypatch)
    expected = effort if effort.strip() else None
    assert AgyAdapter().resolve_model("model-a-high", effort, role="worker") == ("model-a-high", expected)


@pytest.mark.parametrize(
    "model,effort,expected",
    [
        ("model-a-high", "xhigh", ("model-a-high", "xhigh")),
        ("Model A (High)", "medium", ("model-a-high", "medium")),
        ("model-a", "high", ("model-a-high", "high")),
    ],
)
def test_agy_resolve_model_matches_slug_label_and_base_effort(
    monkeypatch: pytest.MonkeyPatch, model: str, effort: str, expected: tuple[str, str]
):
    _stub_agy_models(monkeypatch)
    assert AgyAdapter().resolve_model(model, effort, role="reviewer") == expected


@pytest.mark.parametrize(
    "model,effort,allow_opaque",
    [("model-a", None, False), ("unknown-model", None, False), ("unknown-model", "high", True)],
)
def test_agy_resolve_model_rejects_unavailable_models(
    monkeypatch: pytest.MonkeyPatch, model: str, effort: str | None, allow_opaque: bool
):
    _stub_agy_models(monkeypatch)
    with pytest.raises(RelayError) as exc:
        AgyAdapter().resolve_model(model, effort, role="worker", allow_opaque=allow_opaque)
    assert exc.value.code == "agy_model_unavailable"


def test_agy_clean_env_strips_nested_host_state_and_preserves_network_auth(monkeypatch: pytest.MonkeyPatch):
    stripped = [
        "antigravity_agent",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_LS_ADDRESS",
        "AnTiGrAvItY_MiXeD",
        "AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP",
    ]
    preserved = [
        "http_proxy",
        "https_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH",
        "GIT_SSL_CAINFO",
        "AGY_ADC_AUTH",
        "GEMINI_API_KEY",
    ]
    for key in stripped:
        monkeypatch.setenv(key, f"value-{key}")
    for key in preserved:
        monkeypatch.setenv(key, f"value-{key.upper()}")

    env = agy_mod._clean_env()
    normalized = {key.upper(): value for key, value in env.items()}

    assert not any(key.upper().startswith("ANTIGRAVITY_") for key in env)
    assert "AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP" not in normalized
    for key in preserved:
        assert normalized[key.upper()] == f"value-{key.upper()}"


@pytest.mark.parametrize(
    "role,agent_mode,tool_permission,allow,denies_writes",
    [
        ("worker", "accept-edits", "proceed-in-sandbox", ["command(*)"], False),
        ("reviewer", "", "proceed-in-sandbox", ["command(*)"], True),
        ("readonly", "", "request-review", [], True),
        ("unknown-role", "", "request-review", [], True),
    ],
)
def test_agy_role_settings_fail_closed_and_match_schema(
    role: str,
    agent_mode: str,
    tool_permission: str,
    allow: list[str],
    denies_writes: bool,
):
    settings = agy_mod.build_role_settings(role)
    permissions = settings["permissions"]

    assert settings["agentMode"] == agent_mode
    assert settings["toolPermission"] == tool_permission
    assert settings["allowNonWorkspaceAccess"] is False
    assert settings["disableSlashCommands"] is True
    assert settings["enableTerminalSandbox"] is True
    assert settings["artifactReviewPolicy"] == "always-proceed"
    assert permissions["allow"] == allow
    assert permissions["ask"] == []
    assert set(agy_mod.DENIED_NETWORK_AND_MCP).issubset(permissions["deny"])
    assert ("write_file(*)" in permissions["deny"]) is denies_writes
    if role in ("worker", "reviewer"):
        assert set(agy_mod.DENIED_GIT_MUTATIONS).issubset(permissions["deny"])
    else:
        assert "command(*)" in permissions["deny"]

    pattern = re.compile(r"^(command|read_file|write_file|read_url|execute_url|mcp|unsandboxed)\(.*\)$")
    for rules in permissions.values():
        assert all(pattern.fullmatch(rule) for rule in rules)


def test_agy_role_settings_return_fresh_permission_lists():
    first = agy_mod.build_role_settings("worker")
    first["permissions"]["allow"].append("write_file(*)")
    first["permissions"]["deny"].clear()
    first["permissions"]["ask"].append("command(*)")

    second = agy_mod.build_role_settings("worker")
    assert second["permissions"]["allow"] == ["command(*)"]
    assert second["permissions"]["deny"] == list(agy_mod.DENIED_NETWORK_AND_MCP + agy_mod.DENIED_GIT_MUTATIONS)
    assert second["permissions"]["ask"] == []


def test_agy_write_round_settings_is_utf8_and_never_touches_global_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    home = tmp_path / "isolated-home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    round_dir = tmp_path / "round_01"

    path = agy_mod.write_round_settings(round_dir, "worker")
    payload = path.read_bytes()

    assert path == round_dir / "agy_settings.json"
    assert not payload.startswith(b"\xef\xbb\xbf")
    assert json.loads(payload.decode("utf-8"))["agentMode"] == "accept-edits"
    assert not (home / ".gemini" / "antigravity-cli" / "settings.json").exists()


def test_agy_build_argv_uses_stdin_streaming_and_role_modes(tmp_path: Path):
    adapter = AgyAdapter()
    settings = tmp_path / "agy_settings.json"
    worker = adapter.build_argv(
        binary="agy.exe",
        role="worker",
        model="model-a-high",
        effort="high",
        resume_session_id="conversation-1",
        settings_path=settings,
        timeout=12,
    )

    assert not {"-p", "--print", "--prompt"}.intersection(worker)
    assert worker[worker.index("--input-format") + 1] == "stream-json"
    assert worker[worker.index("--output-format") + 1] == "stream-json"
    assert "--disable-slash-commands" in worker
    assert "--sandbox" in worker
    assert worker[worker.index("--mode") + 1] == "accept-edits"
    assert worker[worker.index("--settings") + 1] == str(settings)
    assert worker[worker.index("--print-timeout") + 1] == "12s"
    assert worker[worker.index("--model") + 1] == "model-a-high"
    assert worker[worker.index("--effort") + 1] == "high"
    assert worker[worker.index("--conversation") + 1] == "conversation-1"

    for role in ("reviewer", "readonly"):
        argv = adapter.build_argv(
            binary="agy.exe",
            role=role,
            model="default",
            effort=None,
            resume_session_id=None,
            settings_path=settings,
            timeout=0,
        )
        assert "--mode" not in argv
        assert "--model" not in argv
        assert "--effort" not in argv
        assert "--conversation" not in argv
        assert "--print-timeout" not in argv


@pytest.mark.parametrize("stdout", ["", " \n\t"])
def test_agy_parse_empty_output_is_an_error(stdout: str):
    parsed = parse_agy_output(stdout)
    assert parsed["format"] == "empty"
    assert parsed["is_error"] is True


def test_agy_parse_non_json_noise_is_unknown_error():
    parsed = parse_agy_output("Fetching models...\nnot json\n")
    assert parsed["format"] == "unknown"
    assert parsed["is_error"] is True


def test_agy_parse_single_json_success_extracts_usage_and_metrics():
    usage = {
        "input_tokens": 10,
        "output_tokens": 20,
        "thinking_tokens": 3,
        "cache_read_tokens": 4,
        "total_tokens": 37,
    }
    parsed = parse_agy_output(json.dumps({
        "conversation_id": "agy-json",
        "status": "SUCCESS",
        "response": "Done",
        "duration_seconds": 1.25,
        "num_turns": 2,
        "usage": usage,
    }))

    assert parsed["format"] == "json"
    assert parsed["is_error"] is False
    assert parsed["response_text"] == "Done"
    assert parsed["usage"] == usage
    assert parsed["duration_seconds"] == 1.25
    assert parsed["num_turns"] == 2


@pytest.mark.parametrize("status", [*sorted(agy_mod.FAILURE_STATUSES), "SOMETHING_NEW"])
def test_agy_parse_single_json_failure_statuses(status: str):
    parsed = parse_agy_output(json.dumps({"status": status, "response": "partial"}))
    assert parsed["format"] == "json"
    assert parsed["status"] == status
    assert parsed["is_error"] is True


@pytest.mark.parametrize("field", ["error", "finished_reason"])
def test_agy_parse_success_with_error_metadata_fails_closed(field: str):
    parsed = parse_agy_output(json.dumps({"status": "SUCCESS", "response": "partial", field: "problem"}))
    assert parsed["is_error"] is True


def test_agy_parse_single_init_line_is_stream_json_not_envelope():
    parsed = parse_agy_output(json.dumps({
        "event": "init",
        "conversation_id": "agy-init-only",
        "init": {"cwd": "."},
    }))

    assert parsed["format"] == "stream-json"
    assert parsed["init_count"] == 1
    assert parsed["result_count"] == 0
    assert parsed["is_error"] is True
    assert parsed["conversation_id"] == "agy-init-only"

    unknown_ev = parse_agy_output(json.dumps({"event": "future_thing", "conversation_id": "agy-future"}))
    assert unknown_ev["format"] == "unknown"
    assert unknown_ev["result_count"] == 0
    assert unknown_ev["is_error"] is True
    assert unknown_ev["conversation_id"] == "agy-future"


@pytest.mark.parametrize("result_response", ["result response", None])
def test_agy_parse_stream_response_prefers_result_or_joins_deltas(result_response: str | None):
    result = {
        "conversation_id": "agy-stream",
        "status": "SUCCESS",
        "duration_seconds": 2,
        "num_turns": 1,
    }
    if result_response is not None:
        result["response"] = result_response
    lines = [
        {"event": "init", "conversation_id": "agy-stream", "init": {"model": "model-a-high"}},
        {
            "event": "step_update",
            "step_update": {"state": "ACTIVE", "step_type": "agent_response", "text_delta": "Hello, "},
        },
        {
            "event": "step_update",
            "step_update": {"state": "DONE", "step_type": "agent_response", "text_delta": "world!"},
        },
        {"event": "result", "result": result},
    ]

    parsed = parse_agy_output("\n".join(json.dumps(line) for line in lines))

    assert parsed["format"] == "stream-json"
    assert parsed["is_error"] is False
    assert parsed["step_count"] == 2
    assert parsed["response_text"] == (result_response or "Hello, world!")


def test_agy_parse_excludes_booleans_from_numeric_metrics():
    parsed = parse_agy_output(json.dumps({
        "status": "SUCCESS",
        "response": "Done",
        "duration_seconds": False,
        "num_turns": True,
        "usage": {
            "input_tokens": True,
            "output_tokens": False,
            "thinking_tokens": True,
            "cache_read_tokens": False,
            "total_tokens": True,
        },
    }))

    assert parsed["usage"] == {}
    assert parsed["num_turns"] is None
    assert parsed["duration_seconds"] is None


def _agy_stream(
    *,
    conversation_id: str | None = "agy-round",
    status: str = "SUCCESS",
    response: str = "Done",
    initialized: bool = True,
    finished_reason: str | None = None,
) -> str:
    events = []
    if initialized:
        events.append({
            "event": "init",
            "init": {
                **({"conversation_id": conversation_id} if conversation_id is not None else {}),
                "model": "model-a-high",
                "cwd": ".",
                "permission_mode": "accept-edits",
                "tools": ["read_file"],
            },
        })
    result = {
        **({"conversation_id": conversation_id} if conversation_id is not None else {}),
        "status": status,
        "response": response,
        "num_turns": 1 if initialized else 0,
        "duration_seconds": 0.5,
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "thinking_tokens": 2,
            "cache_read_tokens": 1,
            "total_tokens": 18,
        },
    }
    if finished_reason is not None:
        result["finished_reason"] = finished_reason
    events.append({"event": "result", "result": result})
    return "\n".join(json.dumps(event) for event in events)


def test_agy_run_round_success_captures_metadata_and_stdin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    captured = {}

    def fake_run_cli(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return RunOutput(exit_code=0, stdout=_agy_stream(), stderr="", duration_ms=25)

    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(agy_mod, "run_cli", fake_run_cli)
    prompt = "Inspect the repository"
    round_dir = tmp_path / "round_01"
    result = AgyAdapter().run_round(
        prompt=prompt,
        cwd=tmp_path,
        role="worker",
        model="model-a-high",
        effort="high",
        resume_session_id=None,
        round_dir=round_dir,
        timeout=30,
    )

    assert result.native_session_id == "agy-round"
    assert result.response_text == "Done"
    assert result.num_turns == 1
    assert result.native_model_keys == ["model-a-high"]
    assert result.raw_meta["usage"]["total_tokens"] == 18
    assert result.raw_meta["mode"] == "accept-edits"
    assert result.raw_meta["settings_path"] == str(round_dir / "agy_settings.json")
    assert (round_dir / "agy_settings.json").is_file()
    assert captured["stdin_text"] == json.dumps(
        {"event": "user", "message": {"content": prompt}}, ensure_ascii=False
    ) + "\n"
    assert len(captured["stdin_text"].splitlines()) == 1


@pytest.mark.parametrize("exit_code", [0, 3])
@pytest.mark.parametrize("initialized", [True, False])
def test_agy_run_round_print_timeout_preserves_only_initialized_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int, initialized: bool
):
    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(
        agy_mod,
        "run_cli",
        lambda *args, **kwargs: RunOutput(
            exit_code=exit_code,
            stdout=_agy_stream(status="ERROR", response="", initialized=initialized, finished_reason="print_timeout"),
            stderr="",
            duration_ms=5,
        ),
    )

    with pytest.raises(RelayError) as exc:
        AgyAdapter().run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="model-a-high",
            effort="high",
            resume_session_id=None,
            round_dir=tmp_path / "round",
            timeout=1,
        )

    assert exc.value.code == "agy_timeout"
    assert exc.value.details["exit_code"] == exit_code
    assert exc.value.details["native_session_id"] == ("agy-round" if initialized else None)
    assert exc.value.details["resumable"] is initialized


@pytest.mark.parametrize("conversation_id", ["../not-safe", "-flag"])
def test_agy_run_round_timeout_rejects_malformed_conversation_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conversation_id: str
):
    stdout = json.dumps({
        "event": "init",
        "conversation_id": conversation_id,
        "init": {"cwd": "."},
    })
    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(
        agy_mod,
        "run_cli",
        lambda *args, **kwargs: RunOutput(
            exit_code=0, stdout=stdout, stderr="", duration_ms=5, timed_out=True
        ),
    )

    with pytest.raises(RelayError) as exc:
        AgyAdapter().run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="model-a-high",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path / "round",
            timeout=1,
        )

    assert exc.value.code == "agy_timeout"
    assert exc.value.details == {"native_session_id": None, "resumable": False}


@pytest.mark.parametrize(
    "stdout",
    [
        json.dumps({"conversation_id": "valid-id", "status": "RUNNING", "num_turns": 0}),
        json.dumps({"event": "future_thing", "conversation_id": "valid-id"}),
        json.dumps({
            "event": "result",
            "result": {"conversation_id": "valid-id", "status": "RUNNING", "num_turns": 0},
        }),
    ],
)
def test_agy_run_round_timeout_does_not_mark_uninitialized_session_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str
):
    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(
        agy_mod,
        "run_cli",
        lambda *args, **kwargs: RunOutput(
            exit_code=0, stdout=stdout, stderr="", duration_ms=5, timed_out=True
        ),
    )

    with pytest.raises(RelayError) as exc:
        AgyAdapter().run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="model-a-high",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path / "round",
            timeout=1,
        )

    assert exc.value.code == "agy_timeout"
    assert exc.value.details == {"native_session_id": None, "resumable": False}


@pytest.mark.parametrize("status", sorted(agy_mod.FAILURE_STATUSES))
@pytest.mark.parametrize("initialized", [True, False])
def test_agy_run_round_rejects_failure_statuses_and_gates_resume_on_initialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, initialized: bool
):
    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(
        agy_mod,
        "run_cli",
        lambda *args, **kwargs: RunOutput(
            exit_code=0,
            stdout=_agy_stream(status=status, response="partial", initialized=initialized),
            stderr="",
            duration_ms=5,
        ),
    )

    with pytest.raises(RelayError) as exc:
        AgyAdapter().run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="model-a-high",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path / "round",
            timeout=1,
        )

    assert exc.value.code == "agy_result_invalid"
    assert exc.value.details["native_session_id"] == ("agy-round" if initialized else None)
    assert exc.value.details["resumable"] is initialized


@pytest.mark.parametrize("initialized", [True, False])
def test_agy_run_round_nonzero_exit_preserves_only_initialized_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initialized: bool
):
    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(
        agy_mod,
        "run_cli",
        lambda *args, **kwargs: RunOutput(
            exit_code=9,
            stdout=_agy_stream(status="ERROR", response="failed", initialized=initialized),
            stderr="exit failed",
            duration_ms=5,
        ),
    )

    with pytest.raises(RelayError) as exc:
        AgyAdapter().run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="model-a-high",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path / "round",
            timeout=1,
        )

    assert exc.value.code == "agy_nonzero_exit"
    assert exc.value.details["native_session_id"] == ("agy-round" if initialized else None)
    assert exc.value.details["resumable"] is initialized


def test_agy_run_round_resume_session_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(
        agy_mod,
        "run_cli",
        lambda *args, **kwargs: RunOutput(
            exit_code=0, stdout=_agy_stream(conversation_id="actual-session"), stderr="", duration_ms=5
        ),
    )

    with pytest.raises(RelayError) as exc:
        AgyAdapter().run_round(
            prompt="continue",
            cwd=tmp_path,
            role="worker",
            model="model-a-high",
            effort=None,
            resume_session_id="expected-session",
            round_dir=tmp_path / "round",
            timeout=1,
        )

    assert exc.value.code == "agy_session_mismatch"


@pytest.mark.parametrize("timed_out", [False, True])
def test_agy_run_round_resume_failure_does_not_overwrite_with_mismatched_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timed_out: bool
):
    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(
        agy_mod,
        "run_cli",
        lambda *args, **kwargs: RunOutput(
            exit_code=0 if timed_out else 1,
            stdout=_agy_stream(conversation_id="wrong-session", status="ERROR", response="boom"),
            stderr="boom",
            duration_ms=5,
            timed_out=timed_out,
        ),
    )

    with pytest.raises(RelayError) as exc:
        AgyAdapter().run_round(
            prompt="continue",
            cwd=tmp_path,
            role="worker",
            model="model-a-high",
            effort=None,
            resume_session_id="expected-session",
            round_dir=tmp_path / "round",
            timeout=1,
        )

    assert exc.value.code == ("agy_timeout" if timed_out else "agy_nonzero_exit")
    assert exc.value.details["native_session_id"] is None
    assert exc.value.details["resumable"] is False


def test_agy_run_round_resume_without_conversation_id_keeps_prior_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(agy_mod, "_resolve_binary", lambda explicit=None: "agy.exe")
    monkeypatch.setattr(
        agy_mod,
        "run_cli",
        lambda *args, **kwargs: RunOutput(
            exit_code=0, stdout=_agy_stream(conversation_id=None), stderr="", duration_ms=5
        ),
    )

    result = AgyAdapter().run_round(
        prompt="continue",
        cwd=tmp_path,
        role="worker",
        model="model-a-high",
        effort=None,
        resume_session_id="prior-session",
        round_dir=tmp_path / "round",
        timeout=1,
    )

    assert result.native_session_id == "prior-session"
    assert any("omitted a valid conversation_id" in warning for warning in result.warnings)


def test_agy_run_round_real_fake_cli_reads_large_stdin_and_clean_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    capture_path = tmp_path / "fake-agy-capture.json"
    body = textwrap.dedent(
        """\
        import json
        import os
        import sys
        from pathlib import Path

        raw = sys.stdin.buffer.read()
        request = json.loads(raw.decode("utf-8"))
        args = sys.argv[1:]
        settings_path = args[args.index("--settings") + 1]
        conversation_id = args[args.index("--conversation") + 1] if "--conversation" in args else "agy-subprocess"
        Path(os.environ["AGY_TEST_CAPTURE"]).write_text(json.dumps({
            "prompt": request["message"]["content"],
            "stdin_ends_newline": raw.endswith(b"\\n"),
            "stdin_lines": len(raw.splitlines()),
            "settings_path": settings_path,
            "settings_exists": Path(settings_path).is_file(),
            "antigravity_keys": [key for key in os.environ if key.upper().startswith("ANTIGRAVITY_")],
            "bootstrap_present": "AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP" in os.environ,
            "https_proxy": os.environ.get("HTTPS_PROXY"),
            "ssl_cert_file": os.environ.get("SSL_CERT_FILE"),
        }), encoding="utf-8")
        events = [
            {"event": "init", "conversation_id": conversation_id, "init": {"model": "model-a-high"}},
            {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "offline"}},
            {"event": "result", "result": {
                "conversation_id": conversation_id,
                "status": "SUCCESS",
                "response": "offline subprocess",
                "num_turns": 1,
                "usage": {"input_tokens": 40000, "output_tokens": 2, "total_tokens": 40002},
            }},
        ]
        for event in events:
            sys.stdout.write(json.dumps(event) + "\\n")
        """
    )
    if os.name == "nt":
        script = tmp_path / "fake_agy.py"
        script.write_text(body, encoding="utf-8")
        executable = tmp_path / "fake_agy.cmd"
        executable.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        executable = tmp_path / "fake_agy"
        executable.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        executable.chmod(0o755)

    monkeypatch.setenv("AGY_TEST_CAPTURE", str(capture_path))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "injected-parent-session")
    monkeypatch.setenv("AGY_REQUIRE_AUTHENTICATED_UI_BOOTSTRAP", "1")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8443")
    monkeypatch.setenv("SSL_CERT_FILE", "test-ca-bundle.pem")
    prompt = "x" * 40_000
    round_dir = tmp_path / "round_01"

    result = AgyAdapter().run_round(
        prompt=prompt,
        cwd=tmp_path,
        role="readonly",
        model="model-a-high",
        effort="high",
        resume_session_id=None,
        round_dir=round_dir,
        timeout=30,
        binary=str(executable),
    )
    captured = json.loads(capture_path.read_text(encoding="utf-8"))

    assert captured["prompt"] == prompt
    assert captured["stdin_ends_newline"] is True
    assert captured["stdin_lines"] == 1
    assert captured["settings_path"] == str(round_dir / "agy_settings.json")
    assert captured["settings_exists"] is True
    assert captured["antigravity_keys"] == []
    assert captured["bootstrap_present"] is False
    assert captured["https_proxy"] == "http://proxy.invalid:8443"
    assert captured["ssl_cert_file"] == "test-ca-bundle.pem"
    assert result.native_session_id == "agy-subprocess"
    assert result.response_text == "offline subprocess"
    assert result.raw_meta["usage"]["input_tokens"] == 40_000


def _adapter_session_stdout(backend: str, sid: str, *, initialized: bool, failed: bool) -> str:
    events: list[dict] = []
    if backend == "agy":
        if initialized:
            events.append({"event": "init", "conversation_id": sid, "init": {"conversation_id": sid}})
        events.append({"event": "result", "result": {
            "conversation_id": sid,
            "status": "ERROR" if failed else "SUCCESS",
            "response": "boom" if failed else "done",
            "num_turns": 1 if initialized else 0,
        }})
    elif backend == "qoder":
        if initialized:
            events.append({"type": "system", "subtype": "init", "session_id": sid})
        events.append({
            "type": "result",
            "subtype": "error_during_execution" if failed else "success",
            "is_error": failed,
            "session_id": sid,
            "result": "boom" if failed else "done",
            "num_turns": 1 if initialized else 0,
        })
    elif backend == "codex":
        if initialized:
            events.append({"type": "thread.started", "thread_id": sid})
        if failed:
            events.append({"type": "error", "session_id": sid, "message": "boom"})
        else:
            events.append({"type": "turn.completed", "session_id": sid})
    elif backend == "claude":
        if initialized:
            events.append({"type": "system", "subtype": "init", "session_id": sid})
        events.append({
            "type": "result",
            "subtype": "error_during_execution" if failed else "success",
            "is_error": failed,
            "session_id": sid,
            "result": "boom" if failed else "done",
        })
    else:
        if initialized:
            events.append({"type": "session.start", "sessionId": sid})
        if failed:
            events.append({"type": "error", "sessionId": sid, "message": "boom"})
        else:
            events.append({"type": "result", "sessionId": sid, "result": "done"})
    return "\n".join(json.dumps(event) for event in events)


_REAL_SESSION_CASES = [
    (agy_mod, AgyAdapter(), "agy", "expected-session", "wrong-session"),
    (claude_mod, ClaudeAdapter(), "claude", "expected-session", "wrong-session"),
    (codex_mod, CodexAdapter(), "codex", "expected-session", "wrong-session"),
    (copilot_mod, CopilotAdapter(), "copilot", "expected-session", "wrong-session"),
    (
        qoder_mod,
        qoder_mod.QoderAdapter(),
        "qoder",
        "11111111-2222-3333-4444-555555555555",
        "55555555-4444-3333-2222-111111111111",
    ),
]


@pytest.mark.parametrize("timed_out", [True, False])
@pytest.mark.parametrize("module,adapter,backend,resume_sid,actual_sid", _REAL_SESSION_CASES)
def test_resumed_failure_never_exposes_mismatched_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module,
    adapter,
    backend: str,
    resume_sid: str,
    actual_sid: str,
    timed_out: bool,
):
    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.CMD")
    monkeypatch.setattr(module, "run_cli", lambda *a, **kw: RunOutput(
        exit_code=0 if timed_out else 1,
        stdout=_adapter_session_stdout(backend, actual_sid, initialized=True, failed=True),
        stderr="boom",
        duration_ms=5,
        timed_out=timed_out,
    ))

    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="continue",
            cwd=tmp_path,
            role="worker",
            model="default",
            effort=None,
            resume_session_id=resume_sid,
            round_dir=tmp_path / "round",
            timeout=1,
        )

    expected_code = f"{backend}_timeout" if timed_out else {
        "agy": "agy_nonzero_exit",
        "claude": "claude_failed",
        "codex": "codex_nonzero_exit",
        "copilot": "copilot_nonzero_exit",
        "qoder": "qoder_nonzero_exit",
    }[backend]
    assert exc.value.code == expected_code
    assert exc.value.details["native_session_id"] is None
    assert exc.value.details["resumable"] is False


@pytest.mark.parametrize("timed_out", [True, False])
@pytest.mark.parametrize("module,adapter,backend,resume_sid,actual_sid", _REAL_SESSION_CASES)
def test_uninitialized_failure_never_exposes_raw_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module,
    adapter,
    backend: str,
    resume_sid: str,
    actual_sid: str,
    timed_out: bool,
):
    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.CMD")
    monkeypatch.setattr(module, "run_cli", lambda *a, **kw: RunOutput(
        exit_code=0 if timed_out else 1,
        stdout=_adapter_session_stdout(backend, actual_sid, initialized=False, failed=True),
        stderr="boom",
        duration_ms=5,
        timed_out=timed_out,
    ))

    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="default",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path / "round",
            timeout=1,
        )

    assert exc.value.details["native_session_id"] is None
    assert exc.value.details["resumable"] is False


@pytest.mark.parametrize(
    "module,stripped",
    [
        (agy_mod, ["antigravity_x", "agy_require_authenticated_ui_bootstrap"]),
        (claude_mod, ["claudecode", "Claude_Code_Entrypoint"]),
        (codex_mod, ["codex_thread_id", "Codex_Session_Id"]),
        (copilot_mod, ["copilot_session_id"]),
        (qoder_mod, ["qoder_session_id", "Qoder_Model", "qoder_working_dir"]),
    ],
    ids=["agy", "claude", "codex", "copilot", "qoder"],
)
def test_clean_env_scrubs_mixed_case_session_variables(
    monkeypatch: pytest.MonkeyPatch, module, stripped: list[str]
):
    for key in stripped:
        monkeypatch.setenv(key, "inherited")
    monkeypatch.setenv("RELAYPASS_TEST_ENV", "preserved")

    env = module._clean_env()
    normalized = {key.upper() for key in env}

    assert all(key.upper() not in normalized for key in stripped)
    assert env["RELAYPASS_TEST_ENV"] == "preserved"


@pytest.mark.parametrize("bad_sid", ["abc&calc", "../bad"])
@pytest.mark.parametrize("module,adapter,backend,resume_sid,actual_sid", _REAL_SESSION_CASES)
def test_build_argv_rejects_unsafe_resume_session_ids(
    tmp_path: Path,
    module,
    adapter,
    backend: str,
    resume_sid: str,
    actual_sid: str,
    bad_sid: str,
):
    kwargs = {
        "binary": "backend.CMD",
        "role": "worker",
        "model": "default",
        "effort": None,
        "resume_session_id": bad_sid,
    }
    if backend in ("codex", "qoder"):
        kwargs["cwd"] = tmp_path

    with pytest.raises(RelayError) as exc:
        adapter.build_argv(**kwargs)

    assert exc.value.code == f"{backend}_session_invalid"
    assert exc.value.details == {"native_session_id": None, "resumable": False}


@pytest.mark.parametrize("raw_sid", [None, "", 12345, True, {"id": "bad"}, "../bad", "abc&calc"])
def test_validate_session_id_rejects_non_strings_and_unsafe_tokens(raw_sid):
    assert base_mod.validate_session_id(raw_sid) is None


def test_qoder_non_string_session_id_is_not_resumable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(qoder_mod, "_find_transcript", lambda sid: pytest.fail("transcript lookup must be skipped"))
    monkeypatch.setattr(qoder_mod, "run_cli", lambda *a, **kw: RunOutput(
        exit_code=0,
        stdout=_worker_success_stdout(12345),
        stderr="",
        duration_ms=5,
    ))

    result = qoder_mod.QoderAdapter().run_round(
        prompt="work",
        cwd=tmp_path,
        role="worker",
        model="GLM-5.4",
        effort=None,
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=1,
    )

    assert result.native_session_id is None
    assert any("12345" in warning for warning in result.warnings)


def test_qoder_malformed_resumed_session_is_structured_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(qoder_mod, "run_cli", lambda *a, **kw: RunOutput(
        exit_code=0,
        stdout=_worker_success_stdout("../not-a-uuid"),
        stderr="",
        duration_ms=5,
    ))

    with pytest.raises(RelayError) as exc:
        qoder_mod.QoderAdapter().run_round(
            prompt="continue",
            cwd=tmp_path,
            role="worker",
            model="GLM-5.4",
            effort=None,
            resume_session_id="11111111-2222-3333-4444-555555555555",
            round_dir=tmp_path,
            timeout=1,
        )

    assert exc.value.code == "qoder_session_mismatch"
    assert exc.value.details == {"native_session_id": None, "resumable": False}


def test_qoder_probe_requires_cwd_flag():
    assert "cwd" in qoder_mod.REQUIRED_FLAGS


def test_claude_ignores_boolean_cost():
    parsed = parse_claude_json(json.dumps({
        "session_id": "sess-cost",
        "result": "done",
        "is_error": False,
        "total_cost_usd": True,
    }))

    assert parsed["cost_usd"] is None


def test_copilot_assembles_deltas_and_complete_messages():
    delta_stdout = "\n".join([
        json.dumps({"type": "session.start", "sessionId": "cop-deltas"}),
        json.dumps({"type": "assistant.message_delta", "data": {"content": "Done.\nRELAY_"}}),
        json.dumps({"type": "assistant.message_delta", "data": {"delta": "STATUS: DONE"}}),
    ])
    assert parse_copilot_jsonl(delta_stdout)["response_text"] == "Done.\nRELAY_STATUS: DONE"

    complete_stdout = "\n".join([
        json.dumps({"type": "assistant.message", "data": {"content": "First message"}}),
        json.dumps({"type": "assistant.message", "data": {"content": "Second message"}}),
    ])
    assert parse_copilot_jsonl(complete_stdout)["response_text"] == "First message\nSecond message"


def test_copilot_final_result_takes_precedence_over_chunks():
    stdout = "\n".join([
        json.dumps({"type": "assistant.message_delta", "data": {"content": "partial "}}),
        json.dumps({"type": "assistant.message_delta", "data": {"content": "chunks"}}),
        json.dumps({"type": "result", "result": "Final\nRELAY_STATUS: DONE"}),
    ])

    assert parse_copilot_jsonl(stdout)["response_text"] == "Final\nRELAY_STATUS: DONE"


def test_codex_resume_preserves_all_message_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    sid = "thr-resume"
    stdout = "\n".join([
        json.dumps({"type": "thread.started", "thread_id": sid}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Earlier analysis"}}),
        json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Final\nRELAY_STATUS: DONE"}}),
    ])
    monkeypatch.setattr(codex_mod, "_resolve_binary", lambda explicit=None: "codex.CMD")
    monkeypatch.setattr(codex_mod, "run_cli", lambda *a, **kw: RunOutput(
        exit_code=0, stdout=stdout, stderr="", duration_ms=5
    ))

    result = CodexAdapter().run_round(
        prompt="continue",
        cwd=tmp_path,
        role="worker",
        model="default",
        effort=None,
        resume_session_id=sid,
        round_dir=tmp_path,
        timeout=1,
    )

    assert result.response_text == "Earlier analysis\nFinal\nRELAY_STATUS: DONE"


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git -C repo push",
        "git -Crepo push",
        "git -C \"my repo\" push",
        "git -C 'my repo' push",
        "git -cuser.name=x push",
        "git --git-dir=.git commit",
        "git --git-dir .git commit",
        "git --git-dir=\".git dir\" commit",
        "git --work-tree=. reset --hard",
        "git -c user.name=x push",
        "git --no-pager -C repo push origin main",
        "git reset --hard",
    ],
)
def test_agy_git_deny_re2_matches_global_option_bypasses(command: str):
    rule = next(rule for rule in agy_mod.DENIED_GIT_MUTATIONS if rule.startswith("command(regex:"))
    pattern = rule.removeprefix("command(regex:").removesuffix(")")

    assert " " not in pattern
    assert re.fullmatch(pattern, command)


@pytest.mark.parametrize("command", ["git status", "git diff --cached", "git log --grep=push"])
def test_agy_git_deny_re2_allows_benign_commands(command: str):
    rule = next(rule for rule in agy_mod.DENIED_GIT_MUTATIONS if rule.startswith("command(regex:"))
    pattern = rule.removeprefix("command(regex:").removesuffix(")")

    assert re.fullmatch(pattern, command) is None


def test_copilot_git_denies_cover_global_options(tmp_path: Path):
    argv = CopilotAdapter().build_argv(
        binary="copilot.CMD",
        role="worker",
        model="default",
        effort=None,
        resume_session_id=None,
    )

    for option in copilot_mod.GIT_GLOBAL_OPTIONS:
        assert f"shell(git {option} push)" in argv
    assert "shell(git --no-pager push)" in argv
    assert "shell(git --no-pager * commit)" in argv


@pytest.mark.parametrize("role", ["worker", "reviewer"])
def test_claude_git_push_denies_are_unconditional(tmp_path: Path, role: str):
    argv = ClaudeAdapter().build_argv(
        binary="claude.CMD",
        role=role,
        model="default",
        effort=None,
        resume_session_id=None,
    )

    denied = argv[argv.index("--disallowed-tools") + 1].split(",")
    expected = claude_mod.GIT_PUSH_DENIALS if role == "worker" else ["Edit", "Write", *claude_mod.GIT_PUSH_DENIALS]
    assert denied == expected
    assert "Bash(git -* push:*)" not in denied

    commands = [
        "git push origin main",
        "git -C repo push",
        "git -c user.name=x push",
        "git --git-dir=.git push",
        "git --work-tree=. push",
        "git --no-pager -C repo push",
    ]
    for command in commands:
        assert any(command.startswith(rule[5:-3]) for rule in claude_mod.GIT_PUSH_DENIALS)


@pytest.mark.parametrize(
    "module,adapter,backend",
    [
        (claude_mod, ClaudeAdapter(), "claude"),
        (codex_mod, CodexAdapter(), "codex"),
        (copilot_mod, CopilotAdapter(), "copilot"),
    ],
)
@pytest.mark.parametrize(
    "raw_sid,resume_sid,error_suffix",
    [
        ("../bad", None, "session_invalid"),
        ("wrong-session", "expected-session", "session_mismatch"),
    ],
)
def test_success_rejects_invalid_or_mismatched_session_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module,
    adapter,
    backend: str,
    raw_sid: str,
    resume_sid: str | None,
    error_suffix: str,
):
    monkeypatch.setattr(module, "_resolve_binary", lambda explicit=None: "backend.CMD")
    monkeypatch.setattr(module, "run_cli", lambda *a, **kw: RunOutput(
        exit_code=0,
        stdout=_adapter_session_stdout(backend, raw_sid, initialized=True, failed=False),
        stderr="",
        duration_ms=5,
    ))

    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="default",
            effort=None,
            resume_session_id=resume_sid,
            round_dir=tmp_path,
            timeout=1,
        )

    assert exc.value.code == f"{backend}_{error_suffix}"
    assert exc.value.details == {"native_session_id": None, "resumable": False}


def test_qoder_parse_stream_json_reports_partial_telemetry():
    stdout = "\n".join([
        json.dumps({"type": "system", "subtype": "init", "session_id": "sid-telemetry", "model": "GLM-5.4"}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "looking"},
            {"type": "tool_use", "name": "Read", "input": {}},
        ]}}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {}},
            {"type": "tool_use", "name": "", "input": {}},
        ]}}),
        json.dumps({"type": "assistant", "message": {"content": "plain text"}}),
    ])

    parsed = qoder_mod.parse_stream_json(stdout)

    assert parsed["assistant_turns"] == 3
    assert parsed["tool_calls"] == 3
    assert parsed["last_tool"] == "Bash"
    assert parsed["stdout_bytes"] == len(stdout.encode("utf-8"))
    # Existing keys and semantics are unchanged.
    assert parsed["session_id"] == "sid-telemetry"
    assert parsed["init_model"] == "GLM-5.4"
    assert parsed["response_text"] == "looking\nplain text"


def test_qoder_timeout_carries_partial_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = qoder_mod.QoderAdapter()
    sid = "11111111-2222-3333-4444-555555555555"
    stdout = "\n".join([
        json.dumps({"type": "system", "subtype": "init", "session_id": sid, "model": "GLM-5.4"}),
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Edit", "input": {}},
        ]}}),
    ])
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(
        qoder_mod,
        "run_cli",
        lambda *a, **kw: RunOutput(exit_code=0, stdout=stdout, stderr="", duration_ms=1234, timed_out=True),
    )

    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="GLM-5.4",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path,
            timeout=7,
        )

    err = exc.value
    assert err.code == "qoder_timeout"
    assert "timed out after 7s" in err.message
    details = err.details
    assert details["native_session_id"] == sid
    assert details["resumable"] is True
    assert details["duration_ms"] == 1234
    assert details["assistant_turns"] == 1
    assert details["tool_calls"] == 1
    assert details["last_tool"] == "Edit"
    assert details["stdout_bytes"] == len(stdout.encode("utf-8"))


def test_qoder_run_round_max_turns_circuit_breaker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = qoder_mod.QoderAdapter()
    sid = "11111111-2222-3333-4444-555555555555"
    stdout = "\n".join([
        json.dumps({"type": "system", "subtype": "init", "session_id": sid, "model": "GLM-5.4"}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read", "input": {}}]}}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}),
        json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {}}]}}),
    ])
    captured: dict = {}

    def fake_run_cli(argv, **kw):
        captured["argv"] = argv
        captured.update(kw)
        return RunOutput(
            exit_code=-1,
            stdout=stdout,
            stderr="",
            duration_ms=42,
            stopped_reason="qoder_max_turns_exceeded",
        )

    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")
    monkeypatch.setattr(qoder_mod, "run_cli", fake_run_cli)

    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="GLM-5.4",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path,
            timeout=60,
            max_turns=2,
        )

    err = exc.value
    assert err.code == "qoder_max_turns_exceeded"
    assert "max_turns=2" in err.message
    details = err.details
    assert details["native_session_id"] == sid
    assert details["resumable"] is True
    assert details["max_turns"] == 2
    assert details["duration_ms"] == 42
    assert details["assistant_turns"] == 3
    assert details["tool_calls"] == 3
    assert details["last_tool"] == "Edit"
    assert details["stdout_bytes"] == len(stdout.encode("utf-8"))

    predicate = captured["line_stop_predicate"]
    assert predicate is not None
    assert predicate(b'{"type": "assistant"}') is None
    assert predicate(b'{"type": "assistant"}') is None
    assert predicate(b'{"type": "assistant"}') == "qoder_max_turns_exceeded"


@pytest.mark.parametrize("bad_max_turns", [0, True, -1])
def test_qoder_run_round_rejects_invalid_max_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_max_turns
):
    adapter = qoder_mod.QoderAdapter()
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli.exe")

    with pytest.raises(RelayError) as exc:
        adapter.run_round(
            prompt="work",
            cwd=tmp_path,
            role="worker",
            model="GLM-5.4",
            effort=None,
            resume_session_id=None,
            round_dir=tmp_path,
            timeout=1,
            max_turns=bad_max_turns,
        )

    assert exc.value.code == "invalid_args"


def test_run_cli_line_stop_predicate_stops_early_and_preserves_stdout(tmp_path: Path):
    script = (
        "import sys, time\n"
        "for i in range(200):\n"
        "    sys.stdout.write('chunk-%d\\n' % i)\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(0.02)\n"
    )
    stdout_path = tmp_path / "stdout.jsonl"

    out = run_cli(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        timeout=30,
        stdout_path=stdout_path,
        line_stop_predicate=lambda line: "stop_here" if line == b"chunk-2" else None,
    )

    assert out.stopped_reason == "stop_here"
    assert out.timed_out is False
    assert out.canceled is False
    assert "chunk-0" in out.stdout
    assert "chunk-2" in out.stdout
    assert "chunk-199" not in out.stdout
    assert stdout_path.read_text(encoding="utf-8").startswith("chunk-0")


def test_qoder_turn_counting_deduplicates_split_assistant_events_by_message_id():
    split_stream = [
        json.dumps({"type": "assistant", "message": {"id": "msg-1", "content": [{"type": "thinking", "thinking": "..."}]}}),
        json.dumps({"type": "assistant", "message": {"id": "msg-1", "content": [{"type": "text", "text": "reading"}]}}),
        json.dumps({"type": "assistant", "message": {"id": "msg-1", "content": [{"type": "tool_use", "name": "Read"}]}}),
        json.dumps({"type": "assistant", "message": {"id": "msg-2", "content": [{"type": "thinking", "thinking": "..."}]}}),
        json.dumps({"type": "assistant", "message": {"id": "msg-2", "content": [{"type": "tool_use", "name": "Edit"}]}}),
    ]
    parsed = qoder_mod.parse_stream_json("\n".join(split_stream))
    assert parsed["assistant_turns"] == 2
    assert parsed["tool_calls"] == 2
    assert parsed["last_tool"] == "Edit"

    predicate = qoder_mod._turn_limit_predicate(2)
    for raw in split_stream:
        assert predicate(raw.encode("utf-8")) is None
    assert (
        predicate(
            json.dumps({"type": "assistant", "message": {"id": "msg-3", "content": [{"type": "text", "text": "more"}]}}).encode(
                "utf-8"
            )
        )
        == "qoder_max_turns_exceeded"
    )


@pytest.mark.parametrize("bad_cw", [0, True, -1])
def test_qoder_context_window_build_argv_and_validation(tmp_path: Path, bad_cw):
    adapter = qoder_mod.QoderAdapter()
    argv_with = adapter.build_argv(
        binary="qodercli",
        cwd=tmp_path,
        role="worker",
        model="DeepSeek-Flash",
        effort="high",
        resume_session_id=None,
        context_window=400000,
    )
    assert argv_with[-2:] == ["--context-window", "400000"]

    argv_without = adapter.build_argv(
        binary="qodercli",
        cwd=tmp_path,
        role="worker",
        model="DeepSeek-Flash",
        effort="high",
        resume_session_id=None,
    )
    assert "--context-window" not in argv_without

    with pytest.raises(RelayError) as exc:
        adapter.build_argv(
            binary="qodercli",
            cwd=tmp_path,
            role="worker",
            model="DeepSeek-Flash",
            effort="high",
            resume_session_id=None,
            context_window=bad_cw,
        )
    assert exc.value.code == "invalid_args"


def test_qoder_run_round_verifies_transcript_context_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    sid = "22222222-2222-2222-2222-222222222222"
    stdout = "\n".join([
        json.dumps({"type": "system", "subtype": "init", "session_id": sid, "model": "DeepSeek-Flash", "tools": ["Read"]}),
        json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": sid, "result": "OK", "modelUsage": {"dfmodel": {"credits": 0.01}}}),
    ])
    t_match = tmp_path / "match.jsonl"
    t_match.write_text(
        json.dumps({"type": "runtime-config", "model": "dfmodel", "reasoningEffort": "high", "contextWindow": 400000}) + "\n",
        encoding="utf-8",
    )
    t_null = tmp_path / "null.jsonl"
    t_null.write_text(
        json.dumps({"type": "runtime-config", "model": "dfmodel", "reasoningEffort": "high", "contextWindow": None}) + "\n",
        encoding="utf-8",
    )
    captured_argvs: list[list[str]] = []

    def fake_run_cli(argv, **kwargs):
        captured_argvs.append(list(argv))
        return RunOutput(exit_code=0, stdout=stdout, stderr="", duration_ms=10, timed_out=False)

    adapter = qoder_mod.QoderAdapter()
    monkeypatch.setattr(qoder_mod, "_resolve_binary", lambda explicit=None: "qodercli")
    monkeypatch.setattr(qoder_mod, "run_cli", fake_run_cli)

    monkeypatch.setattr(qoder_mod, "_find_transcript", lambda session_id: t_match)
    res_ok = adapter.run_round(
        prompt="hi",
        cwd=tmp_path,
        role="readonly",
        model="DeepSeek-Flash",
        effort="high",
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=30,
        context_window=400000,
    )
    assert captured_argvs[-1][-2:] == ["--context-window", "400000"]
    assert res_ok.raw_meta["requested_context_window"] == 400000
    assert res_ok.raw_meta["verified_context_window"] == 400000
    assert res_ok.warnings == []

    monkeypatch.setattr(qoder_mod, "_find_transcript", lambda session_id: t_null)
    res_warn = adapter.run_round(
        prompt="hi",
        cwd=tmp_path,
        role="readonly",
        model="DeepSeek-Flash",
        effort="high",
        resume_session_id=None,
        round_dir=tmp_path,
        timeout=30,
        context_window=400000,
    )
    assert res_warn.raw_meta["requested_context_window"] == 400000
    assert res_warn.raw_meta["verified_context_window"] is None
    assert any("contextWindow=None" in w for w in res_warn.warnings)
