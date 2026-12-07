"""Offline contract tests for the DeepSeek Harness (`dsh`) adapter (zero live CLI calls)."""

from __future__ import annotations

import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

from relaypass.adapters import REAL_BACKENDS, get_adapter
from relaypass.adapters import dsh as dsh_mod
from relaypass.adapters.dsh import DshAdapter, clean_stderr, parse_dsh_jsonl
from relaypass.core import RelayError
from relaypass.process import RunOutput


def _ndjson(*events: object, noise: str = "") -> str:
    lines = [noise] if noise else []
    lines += [json.dumps(ev) for ev in events]
    return "\n".join(lines) + "\n"


def _success_stdout(sid: str = "sess-123", final: str = "Hello\nRELAY_STATUS: DONE\nRELAY_SUMMARY: offline") -> str:
    return _ndjson(
        {"type": "session", "sessionId": sid},
        {"type": "text", "delta": "Hel"},
        {"type": "text", "delta": "lo"},
        {"type": "result", "result": final},
    )


def _make_fake_dsh(tmp_path: Path) -> Path:
    body = textwrap.dedent(
        """\
        import os
        import sys

        args = sys.argv[1:]
        if args == ["--version"]:
            print("dsh 0.4.2 env:DSH_SESSION_ID=" + os.environ.get("DSH_SESSION_ID", "<unset>"))
            raise SystemExit(0)
        if args == ["--help"]:
            print("Usage: dsh [options]")
            for flag in ("profile", "patch", "json", "session-id", "permission-mode", "approval-policy"):
                print("  --" + flag + " <value>")
            raise SystemExit(0)
        raise SystemExit(3)
        """
    )
    if os.name == "nt":
        script = tmp_path / "fake_dsh_cli.py"
        script.write_text(body, encoding="utf-8")
        executable = tmp_path / "fake_dsh.cmd"
        executable.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        executable = tmp_path / "fake_dsh"
        executable.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        executable.chmod(0o755)
    return executable


def _mock_run_round(adapter, tmp_path, monkeypatch, stdout, **run_kwargs):
    captured: dict = {}

    def fake_run_cli(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return RunOutput(
            exit_code=run_kwargs.pop("exit_code", 0),
            stdout=stdout,
            stderr=run_kwargs.pop("stderr", ""),
            duration_ms=5,
            timed_out=run_kwargs.pop("timed_out", False),
        )

    monkeypatch.setattr(dsh_mod, "run_cli", fake_run_cli)
    monkeypatch.setattr(dsh_mod, "_resolve_binary", lambda explicit=None: "dsh.EXE")
    result = adapter.run_round(
        prompt="work",
        cwd=tmp_path,
        role=run_kwargs.pop("role", "worker"),
        model=run_kwargs.pop("model", "vendor-x/model-y"),
        effort=run_kwargs.pop("effort", None),
        resume_session_id=run_kwargs.pop("resume_session_id", None),
        round_dir=tmp_path / "round",
        timeout=5,
    )
    return result, captured


# --- registry / probe -------------------------------------------------------------------------


def test_dsh_is_registered_as_real_backend():
    assert "dsh" in REAL_BACKENDS
    assert get_adapter("dsh").name == "dsh"
    assert isinstance(get_adapter("dsh"), DshAdapter)


def test_dsh_probe_reports_clean_unavailable_when_binary_missing(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(dsh_mod.shutil, "which", lambda name: None)
    probed = DshAdapter().probe()
    assert probed == {"backend": "dsh", "available": False, "error": "dsh not found on PATH; pass --binary or add dsh to PATH"}


@pytest.mark.parametrize("drop", [None, "patch", "session-id", "approval-policy"])
def test_dsh_probe_checks_version_and_required_flags(monkeypatch: pytest.MonkeyPatch, drop: str | None):
    calls: list[tuple[str, ...]] = []

    def fake_quick_call(binary, *args):
        calls.append(args)
        if args == ("--version",):
            return "dsh 0.4.2"
        flags = [f for f in dsh_mod.REQUIRED_FLAGS if f != drop]
        return "Usage: dsh\n" + "\n".join(f"  --{flag} <value>" for flag in flags)

    monkeypatch.setattr(dsh_mod, "_resolve_binary", lambda explicit=None: "dsh.EXE")
    monkeypatch.setattr(dsh_mod, "_quick_call", fake_quick_call)
    probed = DshAdapter().probe()
    assert calls == [("--version",), ("--help",)]
    assert probed["backend"] == "dsh"
    assert probed["binary"] == "dsh.EXE"
    assert probed["version"] == "dsh 0.4.2"
    assert probed["supports_resume"] is True
    assert probed["missing_flags"] == ([drop] if drop else [])
    assert probed["available"] is (drop is None)


def test_dsh_probe_with_real_fake_binary_scrubs_session_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    executable = _make_fake_dsh(tmp_path)
    monkeypatch.setenv("DSH_SESSION_ID", "host-session")
    monkeypatch.setenv("dsh_session_id", "host-session-lower")
    monkeypatch.setenv("DEEPSEEK_HARNESS_SESSION", "host-session-2")
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "home"))

    probed = DshAdapter().probe(binary=str(executable))

    assert probed["available"] is True
    assert probed["missing_flags"] == []
    assert probed["version"] == "dsh 0.4.2 env:DSH_SESSION_ID=<unset>"


# --- model resolution / effort -----------------------------------------------------------------


@pytest.mark.parametrize("effort", ["off", "low", "high", "max"])
def test_dsh_resolve_model_accepts_native_efforts_and_any_model_string(effort: str):
    model, resolved_effort = DshAdapter().resolve_model("some-provider/some-model", effort, role="worker")
    assert (model, resolved_effort) == ("some-provider/some-model", effort)


def test_dsh_resolve_model_defaults_and_trims_without_model_shortcuts():
    adapter = DshAdapter()
    assert adapter.resolve_model(None, None, role="reviewer") == ("default", None)
    assert adapter.resolve_model("  vendor/model  ", None, role="readonly") == ("vendor/model", None)


@pytest.mark.parametrize("effort", ["medium", "xhigh", "HIGH", ""])
def test_dsh_rejects_unsupported_effort_fail_loud(effort: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(RelayError) as exc:
        DshAdapter().resolve_model("m", effort, role="worker")
    assert exc.value.code == "dsh_unsupported_effort"
    assert exc.value.details == {"effort": effort, "supported_efforts": ["off", "low", "high", "max"]}

    with pytest.raises(RelayError) as argv_exc:
        DshAdapter().build_argv(binary="dsh", cwd=tmp_path, role="worker", model="m", effort=effort, resume_session_id=None)
    assert argv_exc.value.code == "dsh_unsupported_effort"

    monkeypatch.setattr(dsh_mod, "run_cli", lambda *a, **kw: pytest.fail("invalid effort must fail before any subprocess"))
    with pytest.raises(RelayError) as run_exc:
        DshAdapter().run_round(
            prompt="p", cwd=tmp_path, role="worker", model="m", effort=effort,
            resume_session_id=None, round_dir=tmp_path, timeout=1,
        )
    assert run_exc.value.code == "dsh_unsupported_effort"


def test_dsh_rejects_model_with_empty_name_after_provider():
    with pytest.raises(RelayError) as exc:
        dsh_mod.build_model_patch("provider/", None)
    assert exc.value.code == "dsh_model_invalid"


# --- argv / patch -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "mode"),
    [("worker", "workspace-write"), ("reviewer", "read-only"), ("readonly", "read-only")],
)
def test_dsh_build_argv_role_modes_stdin_and_order(tmp_path: Path, role: str, mode: str):
    argv = DshAdapter().build_argv(
        binary="dsh.EXE", cwd=tmp_path, role=role, model="m", effort=None,
        resume_session_id=None, patch_path=tmp_path / "dsh_patch.json",
    )
    assert argv == [
        "dsh.EXE", "--profile", "headless",
        "--patch", str(tmp_path / "dsh_patch.json"),
        "--json",
        "--permission-mode", mode,
        "--approval-policy", "never",
        "-",
    ]
    assert "danger-full-access" not in argv


def test_dsh_build_argv_unknown_role_fails_closed_to_read_only(tmp_path: Path):
    argv = DshAdapter().build_argv(binary="dsh", cwd=tmp_path, role="other", model="m", effort=None, resume_session_id=None)
    assert argv[argv.index("--permission-mode") + 1] == "read-only"
    assert "--patch" not in argv
    assert "--session-id" not in argv
    assert argv[-1] == "-"


def test_dsh_build_argv_places_session_id_before_permission_mode(tmp_path: Path):
    argv = DshAdapter().build_argv(
        binary="dsh", cwd=tmp_path, role="reviewer", model="m", effort=None, resume_session_id="sess-123",
    )
    assert argv == [
        "dsh", "--profile", "headless", "--json", "--session-id", "sess-123",
        "--permission-mode", "read-only", "--approval-policy", "never", "-",
    ]


@pytest.mark.parametrize("bad_sid", ["abc&calc", "../bad", "a|b", "a b", "  ", "-x", "a;b", "$(x)", "a\nb"])
def test_dsh_build_argv_rejects_unsafe_resume_session_ids(tmp_path: Path, bad_sid: str):
    with pytest.raises(RelayError) as exc:
        DshAdapter().build_argv(
            binary="dsh", cwd=tmp_path, role="worker", model="m", effort=None, resume_session_id=bad_sid,
        )
    assert exc.value.code == "dsh_session_invalid"
    assert exc.value.details == {"native_session_id": None, "resumable": False}


def test_dsh_build_model_patch_splits_provider_and_carries_effort():
    patch = dsh_mod.build_model_patch("vendor-x/model-y", "high")
    assert patch == [{"id": "agent-default-model", "config": {"model": "model-y", "provider": "vendor-x", "reasoningEffort": "high"}}]

    nested = dsh_mod.build_model_patch("vendor-x/org/model-z", None)
    assert nested[0]["config"] == {"model": "org/model-z", "provider": "vendor-x"}

    bare = dsh_mod.build_model_patch("model-y", "off")
    assert bare[0]["config"] == {"model": "model-y", "reasoningEffort": "off"}


@pytest.mark.parametrize("model", [None, "", "default"])
def test_dsh_patch_omits_model_when_unspecified_but_keeps_effort(model):
    patch = dsh_mod.build_model_patch(model, "low")
    assert patch == [{"id": "agent-default-model", "config": {"reasoningEffort": "low"}}]
    assert dsh_mod.build_model_patch(model, None) == [{"id": "agent-default-model", "config": {}}]


def test_dsh_write_round_patch_only_writes_isolated_file_inside_round_dir(tmp_path: Path):
    round_dir = tmp_path / "rounds" / "r1"
    path = dsh_mod.write_round_patch(round_dir, "vendor-x/model-y", "max")
    assert path == round_dir / "dsh_patch.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == [{"id": "agent-default-model", "config": {"model": "model-y", "provider": "vendor-x", "reasoningEffort": "max"}}]

    assert dsh_mod.write_round_patch(tmp_path / "rounds" / "r2", "default", None) is None
    assert dsh_mod.write_round_patch(tmp_path / "rounds" / "r3", None, None) is None
    assert sorted(p.name for p in (tmp_path / "rounds").iterdir()) == ["r1"]
    assert sorted(p.name for p in round_dir.iterdir()) == ["dsh_patch.json"]


# --- NDJSON parser / stderr --------------------------------------------------------------------


def test_dsh_parse_concatenates_delta_chunks_and_reads_nested_session_id():
    stdout = _ndjson(
        {"type": "session", "session": {"id": "sess-7"}},
        noise="not json",
    ) + _ndjson({"type": "text", "delta": "Hello, "}, {"type": "assistant_message", "delta": "world!"})
    parsed = parse_dsh_jsonl(stdout)
    assert parsed["session_id"] == "sess-7"
    assert parsed["response_text"] == "Hello, world!"
    assert parsed["initialized"] is True
    assert parsed["errors"] == []
    assert parsed["event_count"] == 3
    assert parsed["turn_count"] == 0


@pytest.mark.parametrize("field", ["sessionId", "session_id"])
def test_dsh_parse_reads_flat_session_id_aliases(field: str):
    assert parse_dsh_jsonl(_ndjson({"type": "session", field: "sess-9"}))["session_id"] == "sess-9"


@pytest.mark.parametrize(
    ("terminal_type", "field"),
    [("final", "text"), ("result", "result"), ("done", "answer"), ("turn/end", "output")],
)
def test_dsh_parse_terminal_reply_takes_precedence_over_chunks(terminal_type: str, field: str):
    stdout = _ndjson({"type": "text", "delta": "partial"}, {"type": terminal_type, field: "Final answer"})
    parsed = parse_dsh_jsonl(stdout)
    assert parsed["response_text"] == "Final answer"
    assert parsed["initialized"] is True
    assert parsed["turn_count"] == 1


def test_dsh_parse_terminal_without_text_falls_back_to_chunks_and_last_reply_wins():
    stdout = _ndjson(
        {"type": "message", "text": "line one"},
        {"type": "assistant/message", "content": [{"type": "text", "text": "line "}, {"type": "text", "text": "two"}]},
        {"type": "final", "response": "first final"},
        {"type": "done"},
    )
    parsed = parse_dsh_jsonl(stdout)
    assert parsed["response_text"] == "first final"
    only_chunks = parse_dsh_jsonl(_ndjson({"type": "text", "delta": "a"}, {"type": "text", "delta": "b"}, {"type": "done"}))
    assert only_chunks["response_text"] == "ab"
    separate = parse_dsh_jsonl(_ndjson({"type": "message", "text": "a"}, {"type": "message", "text": "b"}))
    assert separate["response_text"] == "a\nb"


def test_dsh_build_argv_treats_empty_resume_session_id_as_fresh_start(tmp_path: Path):
    argv = DshAdapter().build_argv(binary="dsh", cwd=tmp_path, role="worker", model="m", effort=None, resume_session_id="")
    assert "--session-id" not in argv


@pytest.mark.parametrize("ev_type", ["session", "tool_call", "tool/call", "text", "message", "assistant_message", "assistant/message"])
def test_dsh_parse_marks_known_events_initialized(ev_type: str):
    assert parse_dsh_jsonl(_ndjson({"type": ev_type}))["initialized"] is True
    assert parse_dsh_jsonl(_ndjson({"type": "unknown", "sessionId": "sess-1"}))["initialized"] is False
    assert parse_dsh_jsonl("")["event_count"] == 0


@pytest.mark.parametrize(
    ("event", "message"),
    [
        ({"type": "error", "error": "boom"}, "boom"),
        ({"type": "error", "message": "bad thing"}, "bad thing"),
        ({"type": "result", "reason": {"kind": "error", "message": "quota"}}, "quota"),
        ({"type": "text", "error": {"message": "tool failed"}}, "tool failed"),
        ({"type": "result", "isError": True, "result": "denied"}, "denied"),
        ({"type": "text", "is_error": True, "text": "nope"}, "nope"),
        ({"type": "error"}, "dsh reported an error event (type='error')"),
    ],
)
def test_dsh_parse_detects_error_shapes_without_initializing(event: dict, message: str):
    parsed = parse_dsh_jsonl(_ndjson({"type": "unknown", "delta": "partial"}, event))
    assert parsed["errors"] == [message]
    assert parsed["initialized"] is False
    assert parsed["response_text"] == "partial"


def test_dsh_parse_does_not_treat_falsy_error_fields_as_errors():
    parsed = parse_dsh_jsonl(_ndjson({"type": "result", "error": None, "isError": False, "is_error": 0, "result": "ok"}))
    assert parsed["errors"] == []
    assert parsed["response_text"] == "ok"
    assert parsed["initialized"] is True


def test_dsh_clean_stderr_filters_reasoning_noise_and_ansi():
    noisy = "dsh: reasoning: step 1\n\x1b[2Kreal warning\n  dsh: reasoning: step 2\nplain\n"
    assert clean_stderr(noisy) == "real warning\nplain"
    assert clean_stderr("dsh: reasoning: only\n") == ""
    assert clean_stderr("") == ""


# --- run_round ---------------------------------------------------------------------------------


def test_dsh_run_round_fresh_start_pipes_prompt_and_writes_isolated_patch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh_home"))
    result, captured = _mock_run_round(DshAdapter(), tmp_path, monkeypatch, _success_stdout(), effort="high")

    round_dir = tmp_path / "round"
    assert captured["argv"] == [
        "dsh.EXE", "--profile", "headless",
        "--patch", str(round_dir / "dsh_patch.json"),
        "--json", "--permission-mode", "workspace-write", "--approval-policy", "never", "-",
    ]
    assert captured["kwargs"]["stdin_text"] == "work"
    assert captured["kwargs"]["cwd"] == tmp_path
    assert captured["kwargs"]["stdout_path"] == round_dir / "stdout.jsonl"
    assert captured["kwargs"]["stderr_path"] == round_dir / "stderr.log"
    assert json.loads((round_dir / "dsh_patch.json").read_text(encoding="utf-8")) == [
        {"id": "agent-default-model", "config": {"model": "model-y", "provider": "vendor-x", "reasoningEffort": "high"}}
    ]
    assert not (tmp_path / "dsh_home").exists()

    assert result.backend == "dsh"
    assert result.native_session_id == "sess-123"
    assert result.response_text == "Hello\nRELAY_STATUS: DONE\nRELAY_SUMMARY: offline"
    assert (result.model, result.effort, result.role) == ("vendor-x/model-y", "high", "worker")
    assert (result.exit_code, result.num_turns, result.warnings) == (0, 1, [])
    assert result.raw_meta == {"permission_mode": "workspace-write", "patch_path": str(round_dir / "dsh_patch.json")}


@pytest.mark.parametrize("model", ["default", None])
def test_dsh_run_round_without_model_or_effort_passes_no_patch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model):
    result, captured = _mock_run_round(DshAdapter(), tmp_path, monkeypatch, _success_stdout(), model=model)
    assert "--patch" not in captured["argv"]
    assert captured["argv"] == [
        "dsh.EXE", "--profile", "headless", "--json", "--permission-mode", "workspace-write", "--approval-policy", "never", "-",
    ]
    assert result.raw_meta == {"permission_mode": "workspace-write", "patch_path": None}
    assert not list(tmp_path.rglob("dsh_patch.json"))


def test_dsh_run_round_effort_only_patch_omits_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _, captured = _mock_run_round(DshAdapter(), tmp_path, monkeypatch, _success_stdout(), model="default", effort="low")
    assert captured["argv"][3:5] == ["--patch", str(tmp_path / "round" / "dsh_patch.json")]
    assert json.loads((tmp_path / "round" / "dsh_patch.json").read_text(encoding="utf-8")) == [
        {"id": "agent-default-model", "config": {"reasoningEffort": "low"}}
    ]


def test_dsh_run_round_resume_success_reuses_session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    result, captured = _mock_run_round(
        DshAdapter(), tmp_path, monkeypatch, _success_stdout("sess-123"), resume_session_id="sess-123", role="reviewer",
    )
    assert captured["argv"] == [
        "dsh.EXE", "--profile", "headless", "--patch", str(tmp_path / "round" / "dsh_patch.json"),
        "--json", "--session-id", "sess-123", "--permission-mode", "read-only", "--approval-policy", "never", "-",
    ]
    assert result.native_session_id == "sess-123"
    assert result.warnings == []


@pytest.mark.parametrize(
    ("stdout", "run_kwargs", "code"),
    [
        (_success_stdout("other-9"), {"timed_out": True}, "dsh_timeout"),
        (_success_stdout("other-9"), {"exit_code": 2}, "dsh_nonzero_exit"),
        (_ndjson({"type": "text", "sessionId": "other-9", "error": "boom"}), {}, "dsh_error"),
    ],
    ids=["timeout", "nonzero", "error-event"],
)
def test_dsh_run_round_failures_with_mismatched_session_id_never_overwrite_stored_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str, run_kwargs: dict, code: str
):
    with pytest.raises(RelayError) as exc:
        _mock_run_round(DshAdapter(), tmp_path, monkeypatch, stdout, resume_session_id="expected-1", **run_kwargs)
    assert exc.value.code == code
    assert exc.value.details["native_session_id"] is None
    assert exc.value.details["resumable"] is False


@pytest.mark.parametrize("run_kwargs", [{"timed_out": True}, {"exit_code": 1}, {}], ids=["timeout", "nonzero", "error"])
@pytest.mark.parametrize("sid", ["../bad", 42])
def test_dsh_run_round_failures_with_malformed_session_id_are_not_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_kwargs: dict, sid
):
    stdout = _ndjson({"type": "session", "sessionId": sid}, {"type": "error", "error": "boom"})
    with pytest.raises(RelayError) as exc:
        _mock_run_round(DshAdapter(), tmp_path, monkeypatch, stdout, **run_kwargs)
    assert exc.value.details["native_session_id"] is None
    assert exc.value.details["resumable"] is False


@pytest.mark.parametrize("run_kwargs", [{"timed_out": True}, {"exit_code": 1}], ids=["timeout", "nonzero"])
def test_dsh_run_round_uninitialized_failure_is_not_resumable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_kwargs):
    stdout = _ndjson({"type": "unknown", "sessionId": "sess-1"})
    with pytest.raises(RelayError) as exc:
        _mock_run_round(DshAdapter(), tmp_path, monkeypatch, stdout, **run_kwargs)
    assert exc.value.details["native_session_id"] is None
    assert exc.value.details["resumable"] is False


def test_dsh_run_round_uninitialized_success_with_mismatched_session_fails_closed(tmp_path: Path, monkeypatch):
    stdout = _ndjson({"type": "unknown", "sessionId": "other-9"})
    with pytest.raises(RelayError) as exc:
        _mock_run_round(DshAdapter(), tmp_path, monkeypatch, stdout, resume_session_id="expected-1")
    assert exc.value.code == "dsh_session_mismatch"
    assert exc.value.details == {"native_session_id": None, "resumable": False}


@pytest.mark.parametrize("run_kwargs", [{"timed_out": True}, {"exit_code": 1}, {}], ids=["timeout", "nonzero", "error"])
def test_dsh_run_round_failures_keep_initialized_matching_session_resumable(tmp_path, monkeypatch, run_kwargs):
    stdout = _ndjson({"type": "session", "sessionId": "sess-123"}, {"type": "error", "error": "boom"})
    with pytest.raises(RelayError) as exc:
        _mock_run_round(DshAdapter(), tmp_path, monkeypatch, stdout, **run_kwargs)
    assert exc.value.details["native_session_id"] == "sess-123"
    assert exc.value.details["resumable"] is True
    if not run_kwargs:
        assert exc.value.code == "dsh_error"
        assert exc.value.details["errors"] == ["boom"]
        assert "boom" in exc.value.message


def test_dsh_run_round_success_rejects_malformed_or_mismatched_session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(RelayError) as malformed:
        _mock_run_round(DshAdapter(), tmp_path, monkeypatch, _success_stdout("../bad"))
    assert malformed.value.code == "dsh_session_invalid"
    assert malformed.value.details == {"native_session_id": None, "resumable": False}

    with pytest.raises(RelayError) as mismatch:
        _mock_run_round(DshAdapter(), tmp_path, monkeypatch, _success_stdout("other-9"), resume_session_id="expected-1")
    assert mismatch.value.code == "dsh_session_mismatch"
    assert mismatch.value.details == {"native_session_id": None, "resumable": False}


def test_dsh_run_round_success_without_session_id_warns_and_keeps_resume_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    stdout = _ndjson({"type": "text", "delta": "Hello"}, {"type": "done"})
    result, _ = _mock_run_round(DshAdapter(), tmp_path, monkeypatch, stdout)
    assert result.native_session_id is None
    assert result.response_text == "Hello"
    assert result.warnings == ["dsh JSONL output did not contain a session ID; multi-turn resume unavailable."]

    resumed, _ = _mock_run_round(DshAdapter(), tmp_path, monkeypatch, stdout, resume_session_id="sess-123")
    assert resumed.native_session_id == "sess-123"
    assert resumed.warnings == []


def test_dsh_run_round_empty_output_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(RelayError) as exc:
        _mock_run_round(DshAdapter(), tmp_path, monkeypatch, "", stderr="dsh: reasoning: thinking\nfatal: no auth")
    assert exc.value.code == "dsh_no_output"
    assert exc.value.details == {"native_session_id": None, "resumable": False}
    assert "fatal: no auth" in exc.value.message
    assert "dsh: reasoning:" not in exc.value.message


def test_dsh_run_round_error_detail_uses_cleaned_stderr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(RelayError) as exc:
        _mock_run_round(
            DshAdapter(), tmp_path, monkeypatch, _success_stdout("sess-123"), exit_code=3,
            stderr="dsh: reasoning: step 1\nEAUTH token expired\n",
        )
    assert exc.value.code == "dsh_nonzero_exit"
    assert "EAUTH token expired" in exc.value.message
    assert "dsh: reasoning:" not in exc.value.message
    assert exc.value.details["exit_code"] == 3


def test_dsh_run_round_scrubs_session_env_case_insensitively_and_keeps_home_and_auth(tmp_path, monkeypatch):
    scrubbed = {"DSH_SESSION_ID": "host-1", "dsh_session_id": "host-2", "DeepSeek_Harness_Session": "host-3"}
    kept = {"DSH_HOME": str(tmp_path / "home"), "DEEPSEEK_API_KEY": "sk-test"}
    for key, value in {**scrubbed, **kept}.items():
        monkeypatch.setenv(key, value)

    _, captured = _mock_run_round(DshAdapter(), tmp_path, monkeypatch, _success_stdout())

    env = captured["kwargs"]["env"]
    upper_keys = {key.upper() for key in env}
    assert not upper_keys & dsh_mod.STRIP_ENV_VARS
    assert {key: env[key] for key in kept} == kept


def test_dsh_scrub_env_strips_only_session_variables_case_insensitively():
    source = {
        "DSH_SESSION_ID": "1", "dsh_session_id": "2", "DeepSeek_Harness_Session": "3",
        "DSH_HOME": "/h", "DEEPSEEK_API_KEY": "k", "DSH_SESSION_TOKEN": "t",
    }
    assert dsh_mod.scrub_env(source, names=dsh_mod.STRIP_ENV_VARS) == {"DSH_HOME": "/h", "DEEPSEEK_API_KEY": "k", "DSH_SESSION_TOKEN": "t"}
