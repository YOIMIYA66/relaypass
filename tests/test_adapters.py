"""Unit tests for Qoder, Codex, Claude, and Copilot adapters (offline, mocked subprocess)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from relaypass.adapters import get_adapter
from relaypass.adapters import claude as claude_mod
from relaypass.adapters import codex as codex_mod
from relaypass.adapters import copilot as copilot_mod
from relaypass.adapters import qoder as qoder_mod
from relaypass.adapters.claude import ClaudeAdapter, parse_claude_json
from relaypass.adapters.codex import CodexAdapter, parse_codex_jsonl
from relaypass.adapters.copilot import CopilotAdapter, parse_copilot_jsonl
from relaypass.core import RelayError
from relaypass.process import RunOutput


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
    assert "--disallowed-tools" in cl_argv and "Edit,Write" in cl_argv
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
    ids=["qoder", "codex", "claude", "copilot"],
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
    assert exc.value.details == {"native_session_id": sid, "resumable": True}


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
    assert explicit.details == {"errors": ["upstream failed"], "native_session_id": sid}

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

    assert result.native_session_id == "../not-a-uuid"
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
    assert exc.value.details == {"native_session_id": None, "resumable": False}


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
