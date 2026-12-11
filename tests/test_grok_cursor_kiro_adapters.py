"""Offline unit and contract tests for the Grok, Cursor, and Kiro CLI adapters."""

from __future__ import annotations

import ast
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from relaypass.adapters import cursor as cursor_mod
from relaypass.adapters import grok as grok_mod
from relaypass.adapters import kiro as kiro_mod
from relaypass.core import RelayError
from relaypass.process import RunOutput

ADAPTER_DIR = Path(__file__).resolve().parents[1] / "relaypass" / "adapters"
GROK = SimpleNamespace(module=grok_mod, name="grok", cls=grok_mod.GrokAdapter, resume_flag="--resume",
                       session_vars=("GROK_SESSION_ID", "XAI_SESSION_ID"), api_key="XAI_API_KEY", prompt_via="file")
CURSOR = SimpleNamespace(module=cursor_mod, name="cursor", cls=cursor_mod.CursorAdapter, resume_flag="--resume",
                         session_vars=("CURSOR_SESSION_ID", "CURSOR_CHAT_ID"), api_key="CURSOR_API_KEY", prompt_via="stdin")
KIRO = SimpleNamespace(module=kiro_mod, name="kiro", cls=kiro_mod.KiroAdapter, resume_flag="--resume-id",
                       session_vars=("KIRO_SESSION_ID", "KIRO_CONVERSATION_ID"), api_key="KIRO_API_KEY", prompt_via="stdin")
BACKENDS = [GROK, CURSOR, KIRO]


def _jsonl(*events) -> str:
    return "\n".join(json.dumps(event) for event in events)


def _stdout(backend, *, sid=None, text="Done.\nRELAY_STATUS: DONE", initialized=True, failed=False) -> str:
    """Build a JSONL stream; an uninitialized stream still carries the session ID on an unstructured event."""
    sid = f"{backend.name}-session" if sid is None else sid
    first = {"type": "system", "subtype": "init", "session_id": sid} if initialized else {"type": "ping", "session_id": sid}
    if failed:
        return _jsonl(first, {"type": "error", "session_id": sid, "message": "boom"})
    return _jsonl(first, {"type": "result", "session_id": sid, "result": text, "cost_usd": 0.02, "num_turns": 1,
                          "usage": {"input_tokens": 10, "output_tokens": 5}})


def _stub(monkeypatch, backend, stdout, *, exit_code=0, stderr="", timed_out=False) -> dict:
    captured: dict = {}

    def fake_run_cli(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return RunOutput(exit_code=exit_code, stdout=stdout, stderr=stderr, duration_ms=5, timed_out=timed_out)

    monkeypatch.setattr(backend.module, "_resolve_binary", lambda explicit=None: f"{backend.name}.exe")
    monkeypatch.setattr(backend.module, "run_cli", fake_run_cli)
    return captured


def _run(backend, tmp_path, **overrides):
    kwargs = {"prompt": "work", "cwd": tmp_path, "role": "worker", "model": "default", "effort": None,
              "resume_session_id": None, "round_dir": tmp_path / "round_01", "timeout": 1}
    kwargs.update(overrides)
    return backend.cls().run_round(**kwargs)


def _build(backend, **overrides) -> list[str]:
    kwargs = {"binary": f"{backend.name}.exe", "role": "worker", "model": "default", "effort": None,
              "resume_session_id": None}
    if backend.prompt_via == "file":
        kwargs["prompt_file"] = Path("prompt.md")
    kwargs.update(overrides)
    return backend.cls().build_argv(**kwargs)


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
def test_missing_binary_fails_loud_and_probe_reports_unavailable(monkeypatch, backend):
    monkeypatch.setattr(backend.module.shutil, "which", lambda name: None)
    with pytest.raises(RelayError) as exc:
        backend.module._resolve_binary()
    assert exc.value.code == f"{backend.name}_missing"
    assert backend.cls().probe() == {"backend": backend.name, "available": False, "error": exc.value.message}
    assert backend.module._resolve_binary("explicit.CMD").endswith("explicit.CMD")


def test_cursor_binary_falls_back_from_cursor_agent_to_agent(monkeypatch):
    table = {"cursor-agent": None, "agent": "/tools/agent"}
    monkeypatch.setattr(cursor_mod.shutil, "which", lambda name: table.get(name))
    assert cursor_mod._resolve_binary().endswith("agent")
    table["cursor-agent"] = "/tools/cursor-agent"
    assert cursor_mod._resolve_binary().endswith("cursor-agent")


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
@pytest.mark.parametrize("outcome", ["ok", "nonzero", "oserror", "timeout"])
def test_probe_outcomes(monkeypatch, backend, outcome):
    monkeypatch.setenv(backend.session_vars[0], "inherited")
    monkeypatch.setenv(backend.api_key, "key-kept")
    calls: list[tuple] = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        if outcome == "oserror":
            raise OSError("cannot spawn")
        if outcome == "timeout":
            raise subprocess.TimeoutExpired("cli", 30)
        return subprocess.CompletedProcess(argv, 0 if outcome == "ok" else 1, stdout="1.2.3\n", stderr="")

    monkeypatch.setattr(backend.module, "_resolve_binary", lambda explicit=None: f"{backend.name}.exe")
    monkeypatch.setattr(backend.module.subprocess, "run", fake_run)
    result = backend.cls().probe()
    argv, kwargs = calls[0]
    assert argv == [f"{backend.name}.exe", "--version"]
    assert kwargs["stdin"] is subprocess.DEVNULL and kwargs["timeout"] == 30
    assert backend.session_vars[0] not in kwargs["env"] and kwargs["env"][backend.api_key] == "key-kept"
    expected = {"backend": backend.name, "binary": f"{backend.name}.exe"}
    if outcome == "ok":
        assert result == {**expected, "available": True, "version": "1.2.3", "supports_resume": True}
    elif outcome == "nonzero":
        assert result == {**expected, "available": False, "version": "1.2.3", "supports_resume": True}
    else:
        assert result["available"] is False
        assert {"oserror": "cannot spawn", "timeout": "timed out"}[outcome] in result["error"]


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
@pytest.mark.parametrize(
    "model,expected",
    [(None, "default"), ("default", "default"), ("  default  ", "default"), ("vendor-x", "vendor-x"),
     ("  vendor/opaque-v9  ", "vendor/opaque-v9"), ("0", "0")],
)
def test_resolve_model_defaults_or_keeps_custom_models_opaque(backend, model, expected):
    assert backend.cls().resolve_model(model, None, role="reviewer") == (expected, None)


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
@pytest.mark.parametrize("model", ["", "   ", "\t\n", "-flag", "--model", " -x", "a\x00b", "a\nb", "a\x7fb", 123])
def test_resolve_model_rejects_unsafe_models(backend, model):
    with pytest.raises(RelayError) as exc:
        backend.cls().resolve_model(model, None, role="worker")
    assert exc.value.code == f"{backend.name}_invalid_model"


@pytest.mark.parametrize("backend", [GROK, CURSOR], ids=lambda backend: backend.name)
@pytest.mark.parametrize("effort", ["low", "high", ""])
def test_grok_and_cursor_fail_loud_on_any_effort(backend, effort):
    with pytest.raises(RelayError) as exc:
        backend.cls().resolve_model("default", effort, role="worker")
    assert exc.value.code == f"{backend.name}_unsupported_effort"
    with pytest.raises(RelayError) as exc_build:
        _build(backend, effort=effort)
    assert exc_build.value.code == f"{backend.name}_unsupported_effort"


@pytest.mark.parametrize(
    "effort,expected",
    [*((level, level) for level in kiro_mod.SUPPORTED_EFFORTS), ("  high  ", "high"), ("ultra", None), ("HIGH", None),
     ("", None), ("   ", None)],
)
def test_kiro_effort_must_be_in_whitelist(effort, expected):
    if expected is None:
        with pytest.raises(RelayError) as exc:
            KIRO.cls().resolve_model("default", effort, role="worker")
        assert exc.value.code == "kiro_unsupported_effort"
        assert "max" in exc.value.message
    else:
        assert KIRO.cls().resolve_model("default", effort, role="worker") == ("default", expected)


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
def test_unknown_role_fails_loud_in_resolve_model_and_argv(backend):
    with pytest.raises(RelayError) as exc:
        backend.cls().resolve_model("default", None, role="admin")
    assert exc.value.code == f"{backend.name}_invalid_role"
    with pytest.raises(RelayError) as exc_build:
        _build(backend, role="unknown-role")
    assert exc_build.value.code == f"{backend.name}_invalid_role"


def test_grok_argv_role_isolation_and_prompt_file(tmp_path):
    prompt_file = tmp_path / "prompt.md"
    base = ["grok.exe", "-p", "--prompt-file", str(prompt_file), "--output-format", "streaming-json", "--no-auto-update"]
    worker = _build(GROK, prompt_file=prompt_file, model="grok-x")
    assert worker == [*base, "--permission-mode", "acceptEdits", "--deny", "git push*", "--deny", "git * push*",
                     "--model", "grok-x"]
    for role in ("reviewer", "readonly"):
        argv = _build(GROK, role=role, resume_session_id="sess-1", prompt_file=prompt_file)
        assert argv == [*base, "--sandbox", "read-only", "--permission-mode", "dontAsk", "--resume", "sess-1"]
        assert "--deny" not in argv and "--model" not in argv


def test_cursor_argv_adds_force_only_for_worker():
    base = ["cursor.exe", "-p", "--output-format", "stream-json"]
    worker = _build(CURSOR, binary="cursor.exe", model="gpt-x", resume_session_id="chat-1")
    assert worker == [*base, "--force", "--resume", "chat-1", "--model", "gpt-x"]
    for role in ("reviewer", "readonly"):
        assert _build(CURSOR, binary="cursor.exe", role=role) == base


def test_kiro_argv_trust_isolation_and_explicit_resume_id():
    base = ["kiro-cli.exe", "chat", "--no-interactive", "--output-format", "stream-json"]
    worker = _build(KIRO, binary="kiro-cli.exe", effort="high", model="auto-unique", resume_session_id="k-1")
    assert worker == [*base, "--trust-all-tools", "--resume-id", "k-1", "--model", "auto-unique", "--effort", "high"]
    for role in ("reviewer", "readonly"):
        argv = _build(KIRO, binary="kiro-cli.exe", role=role)
        assert argv == [*base, "--trust-tools", "read,grep,glob,fs_read"]
        assert "--trust-all-tools" not in argv and "--effort" not in argv
    assert "--resume" not in worker


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
def test_clean_env_strips_session_vars_and_keeps_credentials(monkeypatch, backend):
    for index, key in enumerate(backend.session_vars):
        monkeypatch.setenv(key if index == 0 else key.lower(), "inherited")
    monkeypatch.setenv(backend.api_key, "key-kept")
    monkeypatch.setenv("RELAYPASS_TEST_ENV", "preserved")
    env = backend.module._clean_env()
    assert all(key.upper() not in {name.upper() for name in env} for key in backend.session_vars)
    assert env[backend.api_key] == "key-kept"
    assert env["RELAYPASS_TEST_ENV"] == "preserved"


@pytest.mark.parametrize("bad_sid", ["", "../bad", "abc&calc", "-flag"])
@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
def test_invalid_resume_session_id_fails_before_spawn(monkeypatch, backend, bad_sid, tmp_path):
    monkeypatch.setattr(backend.module, "_resolve_binary", lambda explicit=None: f"{backend.name}.exe")
    monkeypatch.setattr(backend.module, "run_cli", lambda *a, **kw: pytest.fail("must not spawn"))
    for invoke in (lambda: _build(backend, resume_session_id=bad_sid),
                   lambda: _run(backend, tmp_path, resume_session_id=bad_sid)):
        with pytest.raises(RelayError) as exc:
            invoke()
        assert exc.value.code == f"{backend.name}_invalid_session_id"
        assert exc.value.details == {"native_session_id": None, "resumable": False}


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
def test_run_round_success_round_trip(tmp_path, monkeypatch, backend):
    monkeypatch.setenv(backend.session_vars[0], "inherited")
    prompt, sid = "x" * 40_000, f"{backend.name}-session"
    captured = _stub(monkeypatch, backend, _stdout(backend))
    result = _run(backend, tmp_path, prompt=prompt, model="vendor-x", resume_session_id=sid, max_output_tokens=4096)
    argv = captured["argv"]
    assert argv[argv.index(backend.resume_flag) + 1] == sid
    assert argv[argv.index("--model") + 1] == "vendor-x"
    assert backend.session_vars[0] not in captured["env"]
    assert captured["stdout_path"] == tmp_path / "round_01" / "stdout.jsonl"
    assert captured["stderr_path"] == tmp_path / "round_01" / "stderr.log"
    if backend.prompt_via == "file":
        prompt_file = tmp_path / "round_01" / "prompt.md"
        raw = prompt_file.read_bytes()
        assert raw.decode("utf-8") == prompt and b"\r" not in raw
        assert argv[argv.index("--prompt-file") + 1] == str(prompt_file)
        assert "stdin_text" not in captured
    else:
        assert captured["stdin_text"] == prompt
        assert not (tmp_path / "round_01" / "prompt.md").exists()
    assert (result.backend, result.model, result.role) == (backend.name, "vendor-x", "worker")
    assert (result.native_session_id, result.response_text) == (sid, "Done.\nRELAY_STATUS: DONE")
    assert (result.cost_usd, result.num_turns, result.duration_ms) == (0.02, 1, 5)
    assert result.raw_meta["usage"] == {"input_tokens": 10, "output_tokens": 5}
    assert result.warnings == []


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
@pytest.mark.parametrize("timed_out", [False, True])
@pytest.mark.parametrize("initialized", [False, True])
def test_failures_expose_only_initialized_session(monkeypatch, backend, tmp_path, timed_out, initialized):
    actual_sid = f"{backend.name}-actual"
    stdout = _stdout(backend, sid=actual_sid, failed=True, initialized=initialized)
    _stub(monkeypatch, backend, stdout, exit_code=0 if timed_out else 1, stderr="boom", timed_out=timed_out)
    expected_code = f"{backend.name}_timeout" if timed_out else f"{backend.name}_nonzero_exit"
    with pytest.raises(RelayError) as exc:
        _run(backend, tmp_path)
    assert exc.value.code == expected_code
    assert exc.value.details["native_session_id"] == (actual_sid if initialized else None)
    assert exc.value.details["resumable"] is initialized
    with pytest.raises(RelayError) as exc_resume:
        _run(backend, tmp_path, resume_session_id="expected-session")
    assert exc_resume.value.code == expected_code
    assert exc_resume.value.details["native_session_id"] is None
    assert exc_resume.value.details["resumable"] is False


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
@pytest.mark.parametrize("failed", [False, True])
def test_mismatched_returned_session_is_never_adopted(monkeypatch, backend, tmp_path, failed):
    _stub(monkeypatch, backend, _stdout(backend, sid=f"{backend.name}-other", failed=failed), exit_code=1 if failed else 0)
    with pytest.raises(RelayError) as exc:
        _run(backend, tmp_path, resume_session_id="expected-session")
    assert exc.value.code == (f"{backend.name}_nonzero_exit" if failed else f"{backend.name}_session_mismatch")
    assert exc.value.details["native_session_id"] is None
    assert exc.value.details["resumable"] is False


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
def test_invalid_returned_session_id_and_missing_session_are_reported(monkeypatch, backend, tmp_path):
    _stub(monkeypatch, backend, _stdout(backend, sid="../bad"))
    with pytest.raises(RelayError) as exc:
        _run(backend, tmp_path)
    assert exc.value.code == f"{backend.name}_invalid_session_id"
    assert exc.value.details == {"native_session_id": None, "resumable": False}
    _stub(monkeypatch, backend, _jsonl({"type": "result", "result": "no session id"}))
    fresh = _run(backend, tmp_path)
    assert fresh.native_session_id is None
    assert any("did not contain a session_id" in warning for warning in fresh.warnings)
    assert _run(backend, tmp_path, resume_session_id="prior-session").native_session_id == "prior-session"
    _stub(monkeypatch, backend, _jsonl({"type": "ping", "session_id": "uninitialized"}))
    assert all(_run(backend, tmp_path, resume_session_id=resume).native_session_id is None for resume in (None, "prior"))

ERROR_EVENTS = [
    {"type": "error", "message": "boom"},
    {"type": "result", "is_error": True, "result": "boom"},
    {"type": "result", "isError": True, "text": "boom"},
    {"type": "result", "error": "boom"},
    {"type": "result", "error": {"message": "boom"}}, {"type": "result", "error": {}, "message": "boom"},
]

@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
@pytest.mark.parametrize("event", ERROR_EVENTS, ids=["type", "is_error", "isError", "error", "error-dict", "error-empty"])
def test_error_events_fail_closed_with_session_details(monkeypatch, backend, tmp_path, event):
    sid = f"{backend.name}-session"
    _stub(monkeypatch, backend, _jsonl({"type": "system", "session_id": sid}, event))
    with pytest.raises(RelayError) as exc:
        _run(backend, tmp_path)
    assert exc.value.code == f"{backend.name}_error"
    assert "boom" in exc.value.message
    assert exc.value.details == {"native_session_id": sid, "resumable": True}


def test_cursor_subtype_error_event_fails_closed():
    event = {"type": "result", "subtype": "error", "result": "boom"}
    assert cursor_mod.parse_stream_json(_jsonl(event))["errors"] == ["boom"]


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
def test_parser_assembles_text_without_duplicating_streamed_deltas(backend):
    parse = backend.module.parse_stream_json
    parsed = parse(_jsonl(
        {"type": "message", "role": "user", "content": "echoed prompt"},
        {"type": "text_delta", "delta": "Hello, "},
        {"type": "assistant.delta", "delta": {"text": "world!"}},
        {"type": "result", "session_id": "sid-1", "error": None, "result": "Hello, world!"},
    ))
    assert parsed["response_text"] == "Hello, world!" and parsed["errors"] == []
    assert parsed["session_id"] == "sid-1" and parsed["initialized"] is True
    assert parse(_jsonl({"type": "result", "error": "", "result": "ok"}))["errors"] == []
    blocks = [{"type": "assistant", "message": {"role": "assistant", "content": "First"}},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "Second"}]}}]
    assert parse(_jsonl(*blocks))["response_text"] == "First\nSecond"
    assert parse(_jsonl({"type": "result", "result": "Only final"}))["response_text"] == "Only final"
    assert parse(_jsonl({"type": "text_delta", "delta": "Done."},
                         {"type": "result", "result": "Done.\nRELAY_STATUS: DONE"}))["response_text"] == (
        "Done.\nRELAY_STATUS: DONE")
    repeated = parse(_jsonl({"type": "result", "result": "streamed only"}, {"type": "final", "final": "streamed only"}))
    assert repeated["response_text"] == "streamed only"


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
def test_parser_tolerates_malformed_lines_with_warnings(monkeypatch, backend, tmp_path):
    _stub(monkeypatch, backend, "not json\n[1, 2]\n" + _stdout(backend) + "\ntrailing noise")
    result = _run(backend, tmp_path)
    assert result.response_text == "Done.\nRELAY_STATUS: DONE"
    assert len(result.warnings) == 1
    assert "3 malformed JSON line(s)" in result.warnings[0]


@pytest.mark.parametrize("backend", BACKENDS, ids=lambda backend: backend.name)
def test_parser_rejects_booleans_in_numeric_fields(monkeypatch, backend, tmp_path):
    result_event = {"type": "result", "session_id": "sid-1", "result": "done", "cost_usd": True,
                    "total_cost_usd": False, "num_turns": True, "duration_ms": True,
                    "usage": {"input_tokens": True, "output_tokens": 5}}
    _stub(monkeypatch, backend, _jsonl({"type": "system", "session_id": "sid-1"}, result_event))
    result = _run(backend, tmp_path)
    assert result.cost_usd is None and result.num_turns is None
    assert result.raw_meta["usage"] == {"output_tokens": 5}
    cursor_parsed = cursor_mod.parse_stream_json(_jsonl({"type": "result", "duration_ms": 1234}))
    assert cursor_parsed["duration_ms"] == 1234.0


def test_parser_session_id_aliases():
    key_sets = ((GROK, ("session_id", "sessionId")), (CURSOR, ("session_id", "chat_id", "sessionId")),
                (KIRO, ("session_id", "sessionId", "conversation_id", "conversationId")))
    for backend, keys in key_sets:
        for key in keys:
            assert backend.module.parse_stream_json(_jsonl({"type": "system", key: "sid-1"}))["session_id"] == "sid-1"
    nested = _jsonl({"type": "system", "session": {"id": "sid-1"}})
    assert grok_mod.parse_stream_json(nested)["session_id"] == "sid-1"
    assert kiro_mod.parse_stream_json(nested)["session_id"] == "sid-1"


@pytest.mark.parametrize(
    "path", [*(ADAPTER_DIR / f"{name}.py" for name in ("grok", "cursor", "kiro")), Path(__file__).resolve()],
    ids=lambda path: path.name,
)
def test_new_files_respect_size_and_hygiene_limits(path):
    assert os.linesep != "\n" or b"\r" not in path.read_bytes()
    text = path.read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 400
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.end_lineno - node.lineno + 1 <= 90, node.name
    if path.parent == ADAPTER_DIR:
        assert not any(marker in text for marker in ("C:\\\\Users", "C:/Users", "D:\\\\", "D:/"))
