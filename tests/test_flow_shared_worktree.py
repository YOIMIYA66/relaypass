"""Regression tests for flow-level shared worktrees (`shared_worktree=True`)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Callable

import pytest

from relaypass import flow as flow_mod
from relaypass import flow_worktree
from relaypass.adapters.fake import FakeAdapter
from relaypass.core import RelayError, RoundResult
from relaypass.flow import agent, flow
from relaypass.flow_worktree import prepare_shared_worktree
from relaypass.policy_worktree import remove_worktree
from relaypass.store import JobStore


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, encoding="utf-8"
    )
    return result.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test User"],
    ):
        _git(repo, *args)
    (repo / "src").mkdir()
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")


def _worktree_list(repo: Path) -> list[str]:
    output = _git(repo, "worktree", "list", "--porcelain")
    return [line.split(" ", 1)[1] for line in output.splitlines() if line.startswith("worktree ")]


def _install_router(
    monkeypatch: pytest.MonkeyPatch, router: Callable[[str, Path], dict[str, Any]]
) -> None:
    def run_round(self, *, prompt, cwd, role, model, effort, resume_session_id, round_dir, timeout, **_):
        resolved = Path(cwd).resolve()
        step = router(prompt, resolved)
        for rel, content in (step.get("writes") or {}).items():
            fp = resolved / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8", newline="\n")
        response = step["response"]
        (round_dir / "stdout.log").write_text(response, encoding="utf-8", newline="\n")
        return RoundResult(
            backend="fake",
            model=model,
            effort=effort,
            role=role,
            native_session_id=resume_session_id or step.get("session_id") or "sess-shared",
            response_text=response,
            exit_code=0,
            duration_ms=2,
        )

    monkeypatch.setattr(FakeAdapter, "run_round", run_round)


def _payload(job_id: str, brief: str, role: str = "worker") -> dict[str, Any]:
    return {
        "job_id": job_id,
        "state": "completed",
        "backend": "fake",
        "model": "fake-worker",
        "role": role,
        "touched_files": [],
        "last_round": {
            "kind": "run",
            "backend": "fake",
            "model": "fake-worker",
            "role": role,
            "duration_ms": 1,
            "parsed": {"status": "DONE", "summary": brief},
            "gate": {"passed": True},
        },
    }


def _read_event() -> dict[str, Any]:
    return {"response": "Read.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: read ok"}


def test_shared_worktree_creates_detached_worktree_and_persists_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    head = _git(repo, "rev-parse", "HEAD")
    _install_router(monkeypatch, lambda prompt, cwd: _read_event())
    events: list[dict[str, Any]] = []

    with flow(repo, state_dir=state, shared_worktree=True, on_event=events.append) as ctx:
        assert ctx.shared_worktree is True and ctx.flow_id is not None
        expected = (state / "flows" / ctx.flow_id / "worktree").resolve()
        assert ctx.shared_worktree_path == expected and ctx.cwd == expected
        assert ctx.source_cwd == repo.resolve()
        assert expected.is_dir() and (expected / ".git").is_file()
        assert _git(expected, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"

        result = ctx.run(agent("fake", "fake-worker", role="readonly"), "inspect", stage="inspect")
        assert result.ok
        summary = ctx.summary()
        assert summary["shared_worktree"] is True
        assert summary["shared_worktree_path"] == str(expected)
        assert summary["source_cwd"] == str(repo.resolve())

        checkpoint_path = state / "flows" / ctx.flow_id / "flow.json"
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        assert checkpoint["shared_worktree"] is True
        assert checkpoint["shared_worktree_path"] == str(expected)
        assert checkpoint["shared_worktree_base_head"] == head
        assert checkpoint["source_cwd"] == str(repo.resolve())

    assert expected.is_dir()
    started = events[0]
    assert started["event"] == "flow_started"
    assert started["shared_worktree"] is True
    assert started["source_cwd"] == str(repo.resolve())
    assert started["shared_worktree_path"] == str(expected)


def test_sequential_steps_share_worktree_and_leave_source_repo_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    original = (repo / "src" / "calc.py").read_text(encoding="utf-8")
    cwds: list[Path] = []
    observed: list[str] = []

    def router(prompt: str, cwd: Path) -> dict[str, Any]:
        cwds.append(cwd)
        if "WRITE_STEP" in prompt:
            return {
                "writes": {"src/shared.txt": "from-step-1\n"},
                "response": "Wrote.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: wrote shared",
            }
        observed.append((cwd / "src" / "shared.txt").read_text(encoding="utf-8"))
        return {"response": "Saw.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: saw shared"}

    _install_router(monkeypatch, router)
    worker = agent("fake", "fake-worker", allow=["src/**"])

    with flow(repo, state_dir=state, shared_worktree=True) as ctx:
        first = ctx.run(worker, "WRITE_STEP shared file", stage="write")
        second = ctx.cycle(worker, "READ_STEP shared file", stage="read")
        assert first.ok and second.ok
        assert first.worktree_path is None and second.worktree_path is None
        wt = ctx.shared_worktree_path
        assert wt is not None and ctx.cwd == wt
        assert cwds == [wt, wt]
        assert (wt / "src" / "shared.txt").read_text(encoding="utf-8") == "from-step-1\n"
        assert ctx.source_cwd == repo.resolve()
        assert not (repo / "src" / "shared.txt").exists()
        assert (repo / "src" / "calc.py").read_text(encoding="utf-8") == original

    assert observed == ["from-step-1\n"]
    assert wt is not None and wt.is_dir()
    assert (wt / "src" / "shared.txt").is_file()


def test_shared_worktree_suppresses_nested_step_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    calls: list[tuple[str, Path, bool]] = []

    def fake_start_job(store: Any, *, brief: str, cwd: Path, job_id: str | None = None, use_worktree: bool = False,
                       role: str = "worker", **_kwargs: Any) -> dict[str, Any]:
        calls.append(("run", Path(cwd).resolve(), use_worktree))
        return _payload(job_id or "job-run", brief, role)

    def fake_run_cycle(store: Any, *, brief: str, cwd: Path, job_id: str | None = None,
                       use_worktree: bool = False, **_kwargs: Any) -> dict[str, Any]:
        calls.append(("cycle", Path(cwd).resolve(), use_worktree))
        return _payload(job_id or "job-cycle", brief)

    monkeypatch.setattr(flow_mod, "start_job", fake_start_job)
    monkeypatch.setattr(flow_mod, "run_cycle", fake_run_cycle)
    monkeypatch.setattr(flow_mod.JobStore, "load_job", lambda *_args, **_kwargs: {"rounds": []})
    worker = agent("fake", "fake-worker", allow=["src/**"], worktree=True)

    with flow(repo, state_dir=state, shared_worktree=True) as ctx:
        first = ctx.run(worker, "run one", stage="run")
        second = ctx.cycle(worker, "cycle one", stage="cycle")
        assert first.ok and second.ok
        assert first.worktree_path is None and second.worktree_path is None
        assert ctx.cwd == ctx.shared_worktree_path
        assert calls == [("run", ctx.cwd, False), ("cycle", ctx.cwd, False)]

    assert [path.resolve() for path in state.rglob("worktree")] == [ctx.shared_worktree_path]


def test_resume_reuses_shared_worktree_and_restores_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    head = _git(repo, "rev-parse", "HEAD")
    cwds: list[Path] = []

    def router(prompt: str, cwd: Path) -> dict[str, Any]:
        cwds.append(cwd)
        name = "step1" if "step1" in prompt else "step2"
        return {
            "writes": {f"src/{name}.txt": f"{name}\n"},
            "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: wrote",
        }

    _install_router(monkeypatch, router)
    worker = agent("fake", "fake-worker", allow=["src/**"])

    with flow(repo, state_dir=state, flow_id="shared-resume", shared_worktree=True) as first_ctx:
        assert first_ctx.run(worker, "step1", stage="step1").ok
        wt = first_ctx.shared_worktree_path
        assert wt == (state / "flows" / "shared-resume" / "worktree").resolve()
        assert (wt / "src" / "step1.txt").read_text(encoding="utf-8") == "step1\n"

    assert len(_worktree_list(repo)) == 2
    with flow(repo, state_dir=state, resume_from="shared-resume", shared_worktree=False) as resumed:
        assert resumed.flow_id == "shared-resume"
        assert resumed.shared_worktree is True
        assert resumed.shared_worktree_path == wt and resumed.cwd == wt
        assert resumed.source_cwd == repo.resolve()
        assert resumed._shared_worktree_base_head == head
        assert resumed.run(worker, "step2", stage="step2").ok
        assert (wt / "src" / "step2.txt").read_text(encoding="utf-8") == "step2\n"

    assert cwds == [wt, wt]
    assert len(_worktree_list(repo)) == 2


def test_resume_rejects_missing_or_escaping_shared_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    _install_router(monkeypatch, lambda prompt, cwd: _read_event())
    reader = agent("fake", "fake-worker", role="readonly")

    with flow(repo, state_dir=state, flow_id="shared-bad", shared_worktree=True) as ctx:
        assert ctx.run(reader, "inspect", stage="inspect").ok
        wt = ctx.shared_worktree_path
    assert wt is not None
    remove_worktree(repo, wt)
    assert not wt.exists()

    with pytest.raises(RelayError) as missing:
        flow(repo, state_dir=state, resume_from="shared-bad")
    assert missing.value.code == "flow_shared_worktree_invalid"

    outside = (tmp_path / "outside").resolve()
    outside.mkdir()
    checkpoint_path = state / "flows" / "shared-bad" / "flow.json"
    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    checkpoint["shared_worktree_path"] = str(outside)
    checkpoint_path.write_text(json.dumps(checkpoint), encoding="utf-8")
    with pytest.raises(RelayError) as escaped:
        flow(repo, state_dir=state, resume_from="shared-bad")
    assert escaped.value.code == "flow_shared_worktree_invalid"


def test_shared_worktree_parallel_workers_fail_closed_while_readonly_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)

    def fake_start_job(store: Any, *, brief: str, job_id: str | None = None, role: str = "worker",
                       **_kwargs: Any) -> dict[str, Any]:
        return _payload(job_id or f"job-{brief}", brief, role)

    monkeypatch.setattr(flow_mod, "start_job", fake_start_job)
    worker = agent("fake", "fake-worker", allow=["src/**"], worktree=True)
    reader = agent("fake", "fake-worker", role="readonly")

    with flow(repo, state_dir=state, shared_worktree=True) as ctx:
        with pytest.raises(RelayError) as exc:
            ctx.parallel([("w1", worker, "a"), ("w2", worker, "b")])
        assert exc.value.code == "flow_parallel_worktree_required"
        assert exc.value.details["tasks"] == ["w1", "w2"]
        assert ctx.trace == []

        solo = ctx.parallel([("w1", worker, "solo")])
        assert [result.ok for result in solo] == [True]

        readers = ctx.parallel([("r1", reader, "A"), ("r2", reader, "B")], max_workers=2)
        assert [result.ok for result in readers] == [True, True]
        assert all(result.ctx is ctx for result in readers)


def test_shared_worktree_requires_git_repository(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "notes.txt").write_text("not a repository\n", encoding="utf-8")

    with pytest.raises(RelayError) as exc:
        flow(plain, state_dir=tmp_path / "state", shared_worktree=True)
    assert exc.value.code == "worktree_requires_git"


def test_prepare_shared_worktree_retries_transient_creation_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    store = JobStore(tmp_path / "state")
    real_create = flow_worktree.create_worktree
    calls: list[Path] = []

    def flaky_create(source_cwd: Path, worktree_path: Path) -> dict[str, str]:
        calls.append(worktree_path)
        if len(calls) < 3:
            raise RelayError("worktree_create_failed", "transient failure")
        return real_create(source_cwd, worktree_path)

    monkeypatch.setattr(flow_worktree, "create_worktree", flaky_create)
    sleeps: list[float] = []
    monkeypatch.setattr(flow_worktree.time, "sleep", sleeps.append)

    wt, head = prepare_shared_worktree(store, repo, "retry-flow", {}, attempts=4)

    assert len(calls) == 3
    assert sleeps == [0.01, 0.02]
    assert wt == (tmp_path / "state" / "flows" / "retry-flow" / "worktree").resolve()
    assert head == _git(repo, "rev-parse", "HEAD")
    assert wt.is_dir()

    def always_fail(source_cwd: Path, worktree_path: Path) -> dict[str, str]:
        raise RelayError("worktree_create_failed", "persistent failure")

    monkeypatch.setattr(flow_worktree, "create_worktree", always_fail)
    monkeypatch.setattr(flow_worktree.time, "sleep", lambda _seconds: None)
    with pytest.raises(RelayError) as exc:
        prepare_shared_worktree(store, repo, "retry-fail", {}, attempts=2)
    assert exc.value.code == "worktree_create_failed"


def test_default_flow_omits_shared_worktree_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    _install_router(monkeypatch, lambda prompt, cwd: _read_event())
    events: list[dict[str, Any]] = []

    with flow(repo, state_dir=state, flow_id="plain-flow", on_event=events.append) as ctx:
        assert ctx.shared_worktree is False and ctx.shared_worktree_path is None
        assert ctx.cwd == repo and ctx.source_cwd == repo.resolve()
        assert ctx.run(agent("fake", "fake-worker", role="readonly"), "inspect", stage="inspect").ok
        summary = ctx.summary()
        assert not any(key.startswith("shared_worktree") for key in summary)
        assert "source_cwd" not in summary

    checkpoint = json.loads((state / "flows" / "plain-flow" / "flow.json").read_text(encoding="utf-8"))
    assert not any(key.startswith("shared_worktree") for key in checkpoint)
    assert "source_cwd" not in checkpoint
    started = events[0]
    assert "shared_worktree" not in started
    assert "shared_worktree_path" not in started
    assert "source_cwd" not in started
