"""Deterministic scripted backend adapter for offline unit and CLI integration tests."""

from __future__ import annotations

import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any

from ..core import RelayError, RoundResult
from .base import BackendAdapter


def _load_step() -> dict[str, Any]:
    raw = os.environ.get("RELAYPASS_FAKE_SCRIPT")
    if not raw:
        return {
            "response": "Fake backend completed.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: default fake response\n",
            "credits": 0.1,
        }
    p = Path(raw)
    if p.is_file():
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
        if not isinstance(data, list) or not data:
            raise RelayError("fake_script_empty", f"Fake script {p} has no steps")
        cursor_path = p.with_suffix(p.suffix + ".cursor")
        idx = int(cursor_path.read_text(encoding="utf-8").strip()) if cursor_path.is_file() else 0
        if idx >= len(data):
            raise RelayError("fake_script_exhausted", f"Fake script {p} exhausted at step {idx}")
        cursor_path.write_text(str(idx + 1), encoding="utf-8")
        return data[idx]
    # Inline JSON
    parsed = json.loads(raw)
    if isinstance(parsed, list):
        return parsed[0]
    return parsed


class FakeAdapter(BackendAdapter):
    name = "fake"
    supports_resume = True

    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        return {
            "backend": self.name,
            "available": True,
            "binary": "builtin:fake",
            "version": "1.0-test",
            "supports_resume": True,
            "models": ["fake-worker", "fake-reviewer"],
        }

    def resolve_model(
        self,
        model: str | None,
        effort: str | None,
        *,
        role: str,
        allow_opaque: bool = False,
        binary: str | None = None,
    ) -> tuple[str, str | None]:
        default_m = "fake-reviewer" if role == "reviewer" else "fake-worker"
        return (model or default_m), (effort or "high")

    def run_round(
        self,
        *,
        prompt: str,
        cwd: Path,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        round_dir: Path,
        timeout: int,
        binary: str | None = None,
        extra_tools: list[str] | None = None,
        **_extra: Any,
    ) -> RoundResult:
        step = _load_step()

        if step.get("expect_role") and step["expect_role"] != role:
            raise RelayError("fake_assert_role", f"Expected role={step['expect_role']}, got {role}")
        if step.get("expect_resume") is True and not resume_session_id:
            raise RelayError("fake_assert_resume", "Expected resume_session_id to be provided")
        if step.get("expect_resume") is False and resume_session_id:
            raise RelayError("fake_assert_fresh", f"Expected fresh session, got resume={resume_session_id}")
        for needle in step.get("expect_prompt_contains") or []:
            if needle not in prompt:
                raise RelayError("fake_assert_prompt", f"Expected prompt to contain {needle!r}")

        # Apply optional filesystem effects (for testing mechanical gates).
        for rel, content in (step.get("writes") or {}).items():
            fp = cwd / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8", newline="\n")
        for rel in step.get("deletes") or []:
            fp = cwd / rel
            if fp.exists():
                fp.unlink()
        if step.get("git_commit"):
            subprocess.run(["git", "-C", str(cwd), "add", "-A"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(cwd), "commit", "-m", str(step["git_commit"])],
                check=True,
                capture_output=True,
            )

        # Raised after filesystem effects so scripted crashes can leave partial edits behind.
        if step.get("raise_error"):
            code, msg = step["raise_error"]
            raise RelayError(str(code), str(msg), details=dict(step.get("error_details") or {}))

        sid = resume_session_id or step.get("session_id") or str(uuid.uuid4())
        response = str(step.get("response") or "")
        (round_dir / "stdout.log").write_text(response, encoding="utf-8", newline="\n")

        return RoundResult(
            backend=self.name,
            model=model,
            effort=effort,
            role=role,
            native_session_id=sid,
            response_text=response,
            exit_code=int(step.get("exit_code", 0)),
            duration_ms=int(step.get("duration_ms", 12)),
            credits=step.get("credits"),
            cost_usd=step.get("cost_usd"),
            num_turns=int(step.get("num_turns", 1)),
            native_model_keys=[model],
            verified_effort=effort,
            warnings=list(step.get("warnings") or []),
            raw_meta={"fake_step": True},
        )
