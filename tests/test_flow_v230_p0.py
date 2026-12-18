"""Integration tests for v2.3.0 P0 flow primitives (shared_worktree + cycle.reviewers)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from relaypass.core import RelayError
from relaypass.flow_spec import parse_flow_spec, run_flow_spec
from relaypass.schemas import build_flow_schema, validate_against_schema


def _init_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True, capture_output=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)


def test_parse_flow_spec_shared_worktree_and_reviewers() -> None:
    raw: dict[str, Any] = {
        "flow": {"id": "p0-flow", "shared_worktree": True},
        "agents": {
            "coder": {"backend": "fake", "model": "m-code", "effort": "high"},
            "arch": {"backend": "fake", "model": "m-arch", "role": "readonly"},
            "elder": {"backend": "fake", "model": "m-elder", "role": "readonly", "effort": "xhigh"},
        },
        "steps": [
            {
                "id": "impl",
                "kind": "cycle",
                "agent": "coder",
                "reviewers": ["arch", "elder"],
                "max_fix_rounds": 2,
                "prompt": "Implement feature",
            }
        ],
    }
    assert validate_against_schema(raw, build_flow_schema()) == []
    spec = parse_flow_spec(raw)
    assert spec.shared_worktree is True
    assert spec.steps[0].reviewers == ("arch", "elder")
    assert spec.steps[0].reviewer is None


@pytest.mark.parametrize(
    ("cycle_extra", "expected_msg"),
    [
        ({"reviewer": "arch", "reviewers": ["elder"]}, "both"),
        ({"reviewers": []}, "must not be empty"),
        ({"reviewers": ["missing"]}, "unknown agent"),
    ],
)
def test_parse_flow_spec_rejects_invalid_reviewers(cycle_extra: dict[str, Any], expected_msg: str) -> None:
    raw: dict[str, Any] = {
        "agents": {
            "coder": {"backend": "fake"},
            "arch": {"backend": "fake", "role": "readonly"},
            "elder": {"backend": "fake", "role": "readonly"},
        },
        "steps": [
            {"id": "impl", "kind": "cycle", "agent": "coder", "prompt": "Do work", **cycle_extra},
        ],
    }
    with pytest.raises(RelayError) as exc_info:
        parse_flow_spec(raw)
    assert exc_info.value.code == "flow_spec_invalid"
    assert expected_msg in exc_info.value.message.lower()


def test_run_flow_spec_passes_shared_worktree_and_reviewers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    state = tmp_path / "state"
    _init_git_repo(repo)
    seen_cwds: list[Path] = []
    seen_reviewers: list[Any] = []

    def fake_start_job(store: Any, **kwargs: Any) -> dict[str, Any]:
        cwd = Path(kwargs["cwd"]).resolve()
        seen_cwds.append(cwd)
        (cwd / "stage1.txt").write_text("from-stage-1\n", encoding="utf-8")
        return {
            "job_id": "job-s1",
            "state": "completed",
            "backend": kwargs["backend"],
            "model": kwargs.get("model") or "m",
            "role": kwargs.get("role", "worker"),
            "cwd": str(cwd),
            "touched_files": ["stage1.txt"],
            "last_round": {
                "kind": "worker",
                "role": "worker",
                "gate": {"passed": True},
                "parsed": {"status": "DONE", "summary": "stage1 ok"},
            },
        }

    def fake_run_cycle(store: Any, **kwargs: Any) -> dict[str, Any]:
        cwd = Path(kwargs["cwd"]).resolve()
        seen_cwds.append(cwd)
        seen_reviewers.append(kwargs.get("reviewers"))
        assert (cwd / "stage1.txt").read_text(encoding="utf-8") == "from-stage-1\n"
        assert kwargs["use_worktree"] is False
        assert kwargs["review"] is True
        return {
            "job_id": "job-s2",
            "state": "ready_for_final_review",
            "backend": kwargs["backend"],
            "model": kwargs.get("model") or "m",
            "role": "worker",
            "cwd": str(cwd),
            "touched_files": ["stage2.txt"],
            "last_review": {"verdict": "PASS", "summary": "all passed", "gate_passed": True},
            "last_round": {"kind": "review", "role": "reviewer", "gate": {"passed": True}},
        }

    monkeypatch.setattr("relaypass.flow.start_job", fake_start_job)
    monkeypatch.setattr("relaypass.flow.run_cycle", fake_run_cycle)
    monkeypatch.setattr(
        "relaypass.store.JobStore.load_job",
        lambda self, job_id: {"job_id": job_id, "rounds": []},
    )

    spec = parse_flow_spec({
        "flow": {"id": "p0-relay", "shared_worktree": True},
        "agents": {
            "coder": {"backend": "fake", "model": "m-code", "worktree": True},
            "arch": {"backend": "fake", "model": "m-arch", "effort": "high", "role": "readonly"},
            "elder": {"backend": "fake", "model": "m-elder", "effort": "xhigh", "role": "readonly"},
        },
        "steps": [
            {"id": "s1", "kind": "run", "agent": "coder", "prompt": "Stage 1"},
            {"id": "s2", "kind": "cycle", "agent": "coder", "reviewers": ["arch", "elder"], "depends_on": ["s1"], "prompt": "Stage 2"},
        ],
    })
    out = run_flow_spec(spec, cwd=repo, state_dir=state)
    assert out["ok"] is True
    assert len(seen_cwds) == 2 and seen_cwds[0] == seen_cwds[1]
    assert seen_cwds[0] != repo.resolve()
    assert not (repo / "stage1.txt").exists()
    assert out["shared_worktree_path"] == str(seen_cwds[0])
    assert seen_reviewers == [[
        {"backend": "fake", "model": "m-arch", "effort": "high", "binary": None},
        {"backend": "fake", "model": "m-elder", "effort": "xhigh", "binary": None},
    ]]
