from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from relaypass.core import RelayError
from relaypass.report import generate_job_report
from relaypass.store import JobStore

XSS = "<script>alert(1)</script>"
ESCAPED_XSS = "&lt;script&gt;alert(1)&lt;/script&gt;"
PATCH_TAIL = "PATCH_TAIL_MARKER"


def _store(tmp_path: Path) -> JobStore:
    return JobStore(tmp_path / "state")


def _full_job(store: JobStore, job_id: str = "job-full") -> str:
    job_dir = store.job_dir(job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    patch = job_dir / "changes.patch"
    patch.write_text(f"diff --git a/src/module.py b/src/module.py\n+{XSS}\n{PATCH_TAIL}\n", encoding="utf-8", newline="\n")
    review = job_dir / "review.md"
    review.write_text(f"P0: guard the parser in src/module.py {XSS}\n", encoding="utf-8", newline="\n")
    store.create_job(
        {
            "job_id": job_id,
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T01:00:00+00:00",
            "state": "ready_for_final_review",
            "cwd": "/repo",
            "role": "worker",
            "backend": "codex",
            "model": "test-model",
            "effort": "high",
            "allow_globs": ["src/**"],
            "deny_globs": ["secrets/**"],
            "verify_cmds": ["python -m pytest -q"],
            "brief": f"Fix edge case X {XSS}",
            "touched_files": ["src/module.py", "tests/test_module.py"],
            "patch_path": str(patch),
            "rounds": [
                {
                    "round_index": 1,
                    "kind": "worker",
                    "role": "worker",
                    "backend": "codex",
                    "model": "test-model",
                    "duration_ms": 1200,
                    "credits": 5.0,
                    "cost_usd": 0.25,
                    "parsed": {"status": "DONE", "summary": f"worker done {XSS}", "question": "", "reason": ""},
                    "gate": {"passed": True, "touched_files": ["src/module.py"], "violations": []},
                },
                {
                    "round_index": 2,
                    "kind": "review",
                    "role": "reviewer",
                    "backend": "claude",
                    "model": "review-model",
                    "duration_ms": 800,
                    "credits": 7.5,
                    "cost_usd": 0.5,
                    "parsed": {"status": "PASS", "summary": "no P0/P1 issues", "question": "", "reason": ""},
                    "gate": {"passed": True, "touched_files": [], "violations": []},
                    "response_path": str(review),
                },
            ],
            "budget": {"exceeded": True, "reason": "max_credits", "total_credits": 12.5, "total_cost_usd": 0.75},
            "last_verify": {
                "passed": False,
                "commands_count": 1,
                "failed_commands": ["python -m pytest -q"],
                "report_path": None,
                "results": [
                    {
                        "command": "python -m pytest -q",
                        "passed": False,
                        "exit_code": 1,
                        "timed_out": False,
                        "duration_ms": 1500,
                        "stdout_tail": f"1 failed {XSS}",
                        "stderr_tail": "",
                    }
                ],
            },
            "last_review": {
                "round_index": 2,
                "backend": "claude",
                "model": "review-model",
                "verdict": "PASS",
                "inferred": False,
                "summary": "no P0/P1 issues",
                "question": "",
                "reason": "",
                "gate_passed": True,
                "gate_violations": [],
                "report_path": str(review),
            },
            "last_error": None,
        }
    )
    return job_id


def _minimal_job(store: JobStore, job_id: str = "job-min") -> str:
    store.create_job(
        {
            "job_id": job_id,
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            "state": "completed",
            "cwd": "/repo",
            "role": "readonly",
            "backend": "claude",
            "model": "test-model",
            "effort": None,
            "allow_globs": [],
            "deny_globs": [],
            "verify_cmds": [],
            "brief": "Inspect error handling.",
            "touched_files": [],
            "patch_path": None,
            "rounds": [],
            "last_verify": None,
            "last_review": None,
            "last_error": None,
        }
    )
    return job_id


def test_markdown_report_returns_content_and_summary(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _full_job(store)

    result = generate_job_report(store, job_id, fmt="md")

    assert result["job_id"] == job_id
    assert result["state"] == "ready_for_final_review"
    assert result["format"] == "markdown"
    assert result["output_path"] is None
    content = result["content"]
    assert isinstance(content, str)
    assert result["bytes"] == len(content.encode("utf-8"))
    assert result["summary"] == {
        "rounds": 2,
        "duration_ms": 2000,
        "credits": 12.5,
        "cost_usd": 0.75,
        "touched_files": 2,
        "patch_included": True,
    }
    for expected in (
        f"# relaypass audit report — {job_id}",
        "| State | ready_for_final_review |",
        "## Task Brief",
        "## Scope Guardrails",
        "## Rounds & Mechanical Gates",
        "### Round 1 — worker (gate PASS)",
        "### Round 2 — review (gate PASS)",
        "## Verification Results",
        "`python -m pytest -q` — exit `1`",
        "## Independent Review",
        "verdict `PASS`",
        "P0: guard the parser in src/module.py",
        "## Touched Files",
        "`tests/test_module.py`",
        "## Changes Patch",
        "diff --git a/src/module.py b/src/module.py",
    ):
        assert expected in content


def test_markdown_report_writes_file_and_omits_inline_content(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _full_job(store)
    output = tmp_path / "reports" / "audit.md"

    result = generate_job_report(store, job_id, output_path=output)

    assert result["content"] is None
    assert result["output_path"] == str(output.resolve())
    assert output.is_file()
    written = output.read_text(encoding="utf-8")
    assert written.startswith(f"# relaypass audit report — {job_id}")
    assert result["bytes"] == len(written.encode("utf-8"))
    assert [item.name for item in output.parent.iterdir()] == ["audit.md"]


def test_html_report_is_standalone_and_escapes_dynamic_fields(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _full_job(store)

    content = generate_job_report(store, job_id, fmt="html")["content"]

    assert content.lower().startswith("<!doctype html>")
    assert "<script" not in content.lower()
    assert "<img" not in content.lower()
    assert "<link" not in content.lower()
    assert re.search(r"""(?:src|href|data)\s*=\s*["']?\s*(?:https?:)?//""", content) is None
    assert "url(" not in content
    assert XSS not in content
    assert content.count(ESCAPED_XSS) >= 5
    for expected in ("<style>", "<details>", "prefers-color-scheme", "Rounds &amp; Mechanical Gates"):
        assert expected in content


def test_report_handles_missing_optional_artifacts(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _minimal_job(store)

    markdown = generate_job_report(store, job_id, fmt="markdown")
    html = generate_job_report(store, job_id, fmt="html")

    assert markdown["summary"] == {
        "rounds": 0,
        "duration_ms": 0,
        "credits": None,
        "cost_usd": None,
        "touched_files": 0,
        "patch_included": False,
    }
    for expected in (
        "_No rounds recorded._",
        "_No verification commands recorded._",
        "_No independent review recorded._",
        "_No touched files recorded._",
    ):
        assert expected in markdown["content"]
    assert "## Changes Patch" not in markdown["content"]
    assert "No rounds recorded." in html["content"]
    assert "Changes Patch" not in html["content"]


def test_invalid_format_raises_invalid_args(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _minimal_job(store)

    with pytest.raises(RelayError) as excinfo:
        generate_job_report(store, job_id, fmt="pdf")

    assert excinfo.value.code == "invalid_args"


def test_patch_is_truncated_at_max_patch_bytes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _full_job(store)

    content = generate_job_report(store, job_id, fmt="markdown", max_patch_bytes=40)["content"]

    assert "[patch truncated: showing the first 40 of" in content
    assert PATCH_TAIL not in content


def test_include_patch_false_skips_patch_section(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _full_job(store)

    result = generate_job_report(store, job_id, fmt="markdown", include_patch=False)

    assert result["summary"]["patch_included"] is False
    assert "## Changes Patch" not in result["content"]


def test_credits_and_cost_sum_rounds_without_double_counting(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = "job-usage"
    store.create_job(
        {
            "job_id": job_id,
            "state": "awaiting_review",
            "cwd": "/repo",
            "role": "worker",
            "backend": "codex",
            "model": "test-model",
            "effort": None,
            "brief": "Sum usage.",
            "touched_files": [],
            "patch_path": None,
            "rounds": [
                {"round_index": 1, "kind": "worker", "duration_ms": 10, "credits": 5.0, "cost_usd": 0.25},
                {
                    "round_index": 2,
                    "kind": "worker",
                    "duration_ms": 20,
                    "usage": {"credits": 2.5, "cost_usd": 0.125},
                    "parsed": {"credits": 99.0, "cost_usd": 99.0, "status": "DONE"},
                },
            ],
            "last_verify": None,
            "last_review": None,
            "last_error": None,
        }
    )

    summary = generate_job_report(store, job_id, fmt="markdown")["summary"]

    assert summary["credits"] == 7.5
    assert summary["cost_usd"] == 0.375
    assert summary["duration_ms"] == 30


def test_missing_job_raises_job_not_found(tmp_path: Path) -> None:
    store = _store(tmp_path)

    with pytest.raises(RelayError) as excinfo:
        generate_job_report(store, "job-absent")

    assert excinfo.value.code == "job_not_found"


def test_report_data_fields_are_typed_for_json(tmp_path: Path) -> None:
    store = _store(tmp_path)
    job_id = _full_job(store)

    result: dict[str, Any] = generate_job_report(store, job_id, fmt="html")

    assert set(result) == {"job_id", "state", "format", "output_path", "bytes", "summary", "content"}
    assert isinstance(result["bytes"], int)
