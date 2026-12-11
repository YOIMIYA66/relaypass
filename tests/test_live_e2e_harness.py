from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = ROOT / "scripts" / "live_e2e.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(HARNESS), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _assert_no_local_identity_leaks(output: str) -> None:
    assert str(Path.home()) not in output
    for name in (os.environ.get("USERNAME", ""), os.environ.get("USER", "")):
        if len(name) >= 3:
            assert name not in output


def test_fake_backend_readonly_conformance_passes_and_reports_clean_json():
    result = _run("--backend", "fake", "--model", "fake-model")

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["backend"] == "fake"
    assert report["mode"] == "readonly"
    assert report["passed"] is True
    assert report["turn1"]["ok"] is True
    assert report["turn1"]["session_established"] is True
    assert report["turn1"]["gate_passed"] is True
    assert report["turn2"]["ok"] is True
    assert report["turn2"]["same_session_id"] is True
    assert report["turn2"]["gate_passed"] is True
    assert report["relaypass_version"]
    assert report["python_version"]
    assert report["timestamp"]
    _assert_no_local_identity_leaks(result.stdout)


def test_fake_backend_markdown_summary_is_emitted():
    result = _run("--backend", "fake", "--markdown")

    assert result.returncode == 0, result.stderr
    assert "# relaypass live E2E conformance" in result.stdout
    assert "- backend: `fake`" in result.stdout
    assert "- passed: `yes`" in result.stdout
    assert "| turn | ok | duration_ms | gate_passed | session | error_code |" in result.stdout
    _assert_no_local_identity_leaks(result.stdout)


def test_fake_backend_worktree_mode_exports_patch_and_keeps_source_clean():
    result = _run("--backend", "fake", "--mode", "worktree")

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["mode"] == "worktree"
    assert report["passed"] is True
    assert report["worktree"]["ok"] is True
    assert report["worktree"]["patch_exported"] is True
    assert report["worktree"]["source_clean"] is True
    _assert_no_local_identity_leaks(result.stdout)
