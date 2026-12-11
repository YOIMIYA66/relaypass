"""Focused tests for real kiro-cli ACP stream-json envelopes."""

from __future__ import annotations

import json

import pytest

from relaypass.adapters import kiro as kiro_mod
from relaypass.core import RelayError
from relaypass.process import RunOutput

REAL_ACP_STREAM = """{"type":"runStarted","data":{"payloadSchema":"acp","acpProtocolVersion":1,"engine":"v2"}}
{"type":"metadata","data":{"sessionId":"088655e8-c76e-43aa-985c-d2d678a35265","contextUsagePercentage":9.41,"reasoning":{"support":"unavailable","effortLevels":[]}}}
{"type":"sessionUpdate","data":{"sessionId":"088655e8-c76e-43aa-985c-d2d678a35265","update":{"sessionUpdate":"agent_message_chunk","content":{"type":"text","text":"OK"}}}}
{"type":"metadata","data":{"sessionId":"088655e8-c76e-43aa-985c-d2d678a35265","meteringUsage":[{"value":0.07075452537313433,"unit":"credit","unitPlural":"credits"}],"turnDurationMs":2104}}
{"type":"runFinished","data":{"sessionId":"088655e8-c76e-43aa-985c-d2d678a35265","status":"success","stopReason":"end_turn","finalText":"OK","finalTextTruncated":false}}"""


def _jsonl(*events: dict) -> str:
    return "\n".join(json.dumps(event) for event in events)


def _run(monkeypatch, tmp_path, stdout: str, *, resume_session_id: str | None = None):
    captured: dict = {}

    def fake_run_cli(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return RunOutput(exit_code=0, stdout=stdout, stderr="", duration_ms=5, timed_out=False)

    monkeypatch.setattr(kiro_mod, "_resolve_binary", lambda explicit=None: "kiro-cli.exe")
    monkeypatch.setattr(kiro_mod, "run_cli", fake_run_cli)
    result = kiro_mod.KiroAdapter().run_round(
        prompt="work",
        cwd=tmp_path,
        role="worker",
        model="default",
        effort=None,
        resume_session_id=resume_session_id,
        round_dir=tmp_path / "round_01",
        timeout=1,
    )
    return result, captured


def test_real_kiro_371_acp_stream_and_round_result(monkeypatch, tmp_path):
    parsed = kiro_mod.parse_stream_json(REAL_ACP_STREAM)
    assert parsed["session_id"] == "088655e8-c76e-43aa-985c-d2d678a35265"
    assert parsed["initialized"] is True
    assert parsed["response_text"] == "OK"
    assert parsed["credits"] == 0.07075452537313433
    assert parsed["errors"] == []
    assert parsed["usage"] == {"contextUsagePercentage": 9.41, "turnDurationMs": 2104}

    result, _ = _run(monkeypatch, tmp_path, REAL_ACP_STREAM)
    assert result.native_session_id == parsed["session_id"]
    assert result.response_text == "OK"
    assert result.credits == 0.07075452537313433
    assert result.raw_meta["usage"] == parsed["usage"]


def test_acp_chunks_merge_with_final_text_and_ignore_non_agent_updates():
    stream = _jsonl(
        {"type": "RunStarted", "data": {"sessionId": "sid-1"}},
        {"type": "sessionUpdate", "data": {"update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Hel"},
        }}},
        {"type": "sessionUpdate", "data": {"update": {
            "sessionUpdate": "agent_message", "content": {"type": "text", "text": "lo"},
        }}},
        {"type": "sessionUpdate", "data": {"update": {
            "sessionUpdate": "tool_call", "content": {"type": "text", "text": "TOOL"},
        }}},
        {"type": "sessionUpdate", "data": {"update": {
            "sessionUpdate": "thought_chunk", "content": {"type": "text", "text": "THOUGHT"},
        }}},
        {"type": "RUNFINISHED", "data": {"status": "success", "finalText": "Hello"}},
    )
    parsed = kiro_mod.parse_stream_json(stream)
    assert parsed["response_text"] == "Hello"
    assert parsed["initialized"] is True
    assert parsed["errors"] == []


@pytest.mark.parametrize(
    "terminal_data",
    [
        {"status": "error", "message": "boom"},
        {"status": "failed", "stopReason": "cancelled"},
        {"status": "success", "error": {}},
    ],
    ids=["error-status", "failed-status", "empty-error-object"],
)
def test_failed_acp_run_preserves_resumable_session(monkeypatch, tmp_path, terminal_data):
    sid = "088655e8-c76e-43aa-985c-d2d678a35265"
    stream = _jsonl(
        {"type": "runStarted", "data": {"sessionId": sid}},
        {"type": "runFinished", "data": {"sessionId": sid, **terminal_data}},
    )
    with pytest.raises(RelayError) as exc:
        _run(monkeypatch, tmp_path, stream)
    assert exc.value.code == "kiro_error"
    assert exc.value.details == {"native_session_id": sid, "resumable": True}


def test_successful_acp_run_allows_null_error(monkeypatch, tmp_path):
    stream = _jsonl(
        {"type": "runStarted", "data": {"sessionId": "sid-1"}},
        {"type": "runFinished", "data": {
            "sessionId": "sid-1", "status": "success", "error": None, "finalText": "OK",
        }},
    )
    result, _ = _run(monkeypatch, tmp_path, stream)
    assert result.response_text == "OK"
    assert result.native_session_id == "sid-1"
    assert result.credits is None
    assert result.warnings == []


def test_acp_resume_uses_exact_id_and_rejects_mismatch(monkeypatch, tmp_path):
    def stream(sid: str) -> str:
        return _jsonl(
            {"type": "runStarted", "data": {"sessionId": sid}},
            {"type": "runFinished", "data": {"sessionId": sid, "status": "success", "finalText": "OK"}},
        )

    result, captured = _run(monkeypatch, tmp_path, stream("prior-session"), resume_session_id="prior-session")
    argv = captured["argv"]
    assert argv[argv.index("--resume-id") + 1] == "prior-session"
    assert result.native_session_id == "prior-session"

    with pytest.raises(RelayError) as exc:
        _run(monkeypatch, tmp_path, stream("other-session"), resume_session_id="prior-session")
    assert exc.value.code == "kiro_session_mismatch"
    assert exc.value.details == {"native_session_id": None, "resumable": False}


@pytest.mark.parametrize("ev_type", ["error", "runError"])
def test_acp_error_envelopes_fail_closed(ev_type):
    parsed = kiro_mod.parse_stream_json(_jsonl(
        {"type": "runStarted", "data": {"sessionId": "sid-1"}},
        {"type": ev_type, "data": {"sessionId": "sid-1", "error": {"message": "boom"}}},
    ))
    assert parsed["errors"] == ["boom"]
    assert parsed["session_id"] == "sid-1"


def test_acp_metering_sums_only_real_credit_numbers_and_rejects_boolean_usage():
    parsed = kiro_mod.parse_stream_json(_jsonl({"type": "metadata", "data": {
        "meteringUsage": [
            {"unit": "credit", "value": 0.1},
            {"unit": "credits", "value": 0.2},
            {"unit": "CREDIT", "value": 0.3},
            {"unit": "credit", "value": True},
            {"unit": "token", "value": 100},
            {"unit": "credit", "value": "0.4"},
        ],
        "turnDurationMs": True,
        "contextUsagePercentage": 12.5,
    }}))
    assert parsed["credits"] == pytest.approx(0.6)
    assert parsed["usage"] == {"contextUsagePercentage": 12.5}
