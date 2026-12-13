"""Regression tests for v1.5.0 CLI wiring: stats, schema, completions, and docs schemas."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from relaypass import cli
from relaypass.schemas import SCHEMA_DRAFT, SCHEMA_FILENAMES, SCHEMA_TARGETS
from relaypass.store import JobStore


def _seed_state(state_dir: Path) -> JobStore:
    store = JobStore(state_dir)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    job_dir = store.jobs_dir / "job-v150-1"
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "job.json").write_text(
        json.dumps(
            {
                "job_id": "job-v150-1",
                "created_at": now_iso,
                "updated_at": now_iso,
                "state": "ready_for_final_review",
                "backend": "alpha",
                "rounds": [
                    {
                        "kind": "worker",
                        "backend": "alpha",
                        "model": "model-a",
                        "duration_ms": 1200,
                        "credits": 1.5,
                        "cost_usd": 0.05,
                        "gate": {"passed": True, "violations": []},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return store


def test_stats_cli_json_markdown_csv_and_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    store = _seed_state(tmp_path / "state")
    base = ["stats", "--state-dir", str(store.root)]

    assert cli.main([*base, "--pretty"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["total_jobs"] == 1
    assert payload["summary"]["total_credits"] == 1.5
    assert payload["by_backend"][0]["backend"] == "alpha"

    assert cli.main([*base, "--backend", "alpha", "--days", "7", "--format", "markdown", "--raw"]) == 0
    md = capsys.readouterr().out
    assert "## relaypass stats" in md
    assert str(tmp_path) not in md

    assert cli.main([*base, "--format", "csv", "--raw"]) == 0
    rows = list(csv.DictReader(io.StringIO(capsys.readouterr().out)))
    assert len(rows) == 1 and rows[0]["backend"] == "alpha"

    out_file = tmp_path / "out" / "stats.md"
    assert cli.main([*base, "--format", "md", "--output", str(out_file)]) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["output_path"] == str(out_file.resolve())
    assert envelope["content"] is None
    assert out_file.is_file()


def test_stats_cli_rejects_conflicting_raw_output_and_invalid_days(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _seed_state(tmp_path / "state")
    assert cli.main(["stats", "--state-dir", str(store.root), "--raw", "--output", str(tmp_path / "x.md")]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "conflicting_args"

    assert cli.main(["stats", "--state-dir", str(store.root), "--days", "0"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "invalid_args"


@pytest.mark.parametrize("target", SCHEMA_TARGETS)
def test_schema_cli_emits_individual_schema(target: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["schema", target, "--pretty"]) == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["$schema"] == SCHEMA_DRAFT
    assert payload["$id"].endswith(SCHEMA_FILENAMES[target])


def test_schema_cli_emits_all_and_exports_to_directory(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["schema"]) == 0
    all_payload = json.loads(capsys.readouterr().out)
    assert set(all_payload["schemas"]) == set(SCHEMA_TARGETS)
    assert all_payload["written_files"] == []

    out_dir = tmp_path / "exported-schemas"
    assert cli.main(["schema", "--output", str(out_dir)]) == 0
    exported = json.loads(capsys.readouterr().out)
    assert exported["schemas"] == list(SCHEMA_TARGETS)
    assert len(exported["written_files"]) == 3
    for filename in SCHEMA_FILENAMES.values():
        assert (out_dir / filename).is_file()


@pytest.mark.parametrize("shell", ("bash", "zsh", "powershell"))
def test_completions_include_v150_commands_and_stream_flag(shell: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["completions", shell]) == 0
    script = capsys.readouterr().out
    for token in ("stats", "schema", "--stream-events"):
        assert token in script, (shell, token)
