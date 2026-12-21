"""Offline deterministic tests for relaypass.flow using backend="fake" in temporary git repos."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

import pytest

from relaypass import flow as flow_mod
from relaypass.adapters.fake import FakeAdapter
from relaypass.core import RelayError, RoundResult
from relaypass.flow import AgentSpec, FlowContext, StepResult, agent, flow
from relaypass.store import JobStore


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test User"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    (repo / "src").mkdir()
    (repo / "src" / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)


def _script(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, steps: Any) -> Path:
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(steps), encoding="utf-8")
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(path))
    return path


def _install_router(
    monkeypatch: pytest.MonkeyPatch, router: Callable[[str], dict[str, Any]], seen: list[str] | None = None
) -> None:
    """Replace FakeAdapter.run_round with a prompt-driven router (deterministic under concurrency)."""

    def run_round(self, *, prompt, cwd, role, model, effort, resume_session_id, round_dir, timeout, **_):
        step = router(prompt)
        if seen is not None:
            seen.append(prompt)
        if step.get("expect_role") and step["expect_role"] != role:
            raise RelayError("fake_assert_role", f"Expected role={step['expect_role']}, got {role}")
        if step.get("expect_resume") is True and not resume_session_id:
            raise RelayError("fake_assert_resume", "Expected resume_session_id to be provided")
        for rel, content in (step.get("writes") or {}).items():
            fp = cwd / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8", newline="\n")
        response = step["response"]
        (round_dir / "stdout.log").write_text(response, encoding="utf-8", newline="\n")
        return RoundResult(
            backend="fake",
            model=model,
            effort=effort,
            role=role,
            native_session_id=resume_session_id or step.get("session_id") or "sess-router",
            response_text=response,
            exit_code=0,
            duration_ms=int(step.get("duration_ms", 5)),
        )

    monkeypatch.setattr(FakeAdapter, "run_round", run_round)


def test_agent_spec_is_frozen_and_with_overrides_are_functional():
    coder = agent("fake", "fake-worker", allow=["src/**"], deny=["secret.txt"], verify_cmds=["echo ok"])
    assert isinstance(coder, AgentSpec)
    assert coder.allow == ("src/**",) and coder.deny == ("secret.txt",) and coder.verify_cmds == ("echo ok",)
    bare = agent("fake", allow="src/**", deny="src/secret.py")
    assert bare.allow == ("src/**",) and bare.deny == ("src/secret.py",)
    assert bare.with_(deny="src/other.py").deny == ("src/other.py",)
    assert coder.role == "worker" and coder.forbid_commit is True and coder.worktree is False

    narrower = coder.with_(allow=["src/calc.py"], role="readonly", timeout=30)
    assert narrower.allow == ("src/calc.py",) and narrower.role == "readonly" and narrower.timeout == 30
    assert narrower.deny == coder.deny and narrower.backend == "fake" and narrower.model == "fake-worker"
    assert coder.allow == ("src/**",) and coder.role == "worker" and coder.timeout == 900

    with pytest.raises(Exception):
        coder.allow = ()  # type: ignore[misc]
    with pytest.raises(TypeError):
        coder.with_(alloww=["typo"])
    with pytest.raises(AttributeError):
        coder.missing  # type: ignore[attr-defined]


def test_run_reply_review_accept_multi_turn_pipeline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    _script(
        monkeypatch,
        tmp_path,
        "pipeline",
        [
            {
                "session_id": "sess-flow-1",
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Fixed add.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: fixed operator",
                "duration_ms": 10,
            },
            {
                "expect_resume": True,
                "writes": {"src/calc.py": "def add(a, b):\n    \"\"\"Add.\"\"\"\n    return a + b\n"},
                "response": "Docstring added.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: added docstring",
                "duration_ms": 7,
            },
            {
                "expect_role": "reviewer",
                "expect_resume": False,
                "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: looks good",
                "duration_ms": 3,
            },
        ],
    )
    coder = agent("fake", "fake-worker", allow=["src/calc.py"])
    reviewer = agent("fake", "fake-reviewer", role="readonly")

    with flow(repo, state_dir=state, quiet=True) as ctx:
        assert isinstance(ctx, FlowContext)
        first = ctx.run(coder, "Fix add() in src/calc.py", stage="fix", job_id="flow-pipeline")
        assert isinstance(first, StepResult)
        assert first.job_id == "flow-pipeline" and first.state == "awaiting_review" and first.status == "DONE"
        assert first.summary == "fixed operator" and first.gate_passed is True and first.ok is True
        assert first.touched_files == ["src/calc.py"]
        assert "Fixed add." in first.response_text
        assert first.patch_path is None and first.worktree_path is None

        second = first.reply("Also add a short docstring")
        assert second.job_id == first.job_id and second.state == "awaiting_review" and second.ok
        assert '"""Add."""' in (repo / "src" / "calc.py").read_text(encoding="utf-8")

        verdict = second.review(reviewer, brief="focus on src/calc.py")
        assert verdict.state == "ready_for_final_review" and verdict.status == "PASS"
        assert verdict.summary == "looks good" and verdict.ok is True

        accepted = verdict.accept(note="ship it")
        assert accepted["state"] == "accepted" and accepted["acceptance"]["note"] == "ship it"
        assert ctx.store.load_job("flow-pipeline")["state"] == "accepted"

        summary = ctx.summary()
        assert summary["total_steps"] == 3 and summary["all_gates_passed"] is True
        assert summary["total_duration_ms"] == 20
        assert [e["kind"] for e in summary["trace"]] == ["run", "reply", "review"]
        assert summary["trace"][1]["role"] == "worker" and summary["trace"][2]["role"] == "reviewer"
        assert summary["trace"][2]["backend"] == "fake" and summary["trace"][2]["model"] == "fake-reviewer"
        assert summary["trace"][2]["brief"] == "focus on src/calc.py"
        assert all(e["stage"] == "fix" and e["job_id"] == "flow-pipeline" for e in summary["trace"])


def test_auto_revert_on_gate_fail_restores_workspace_and_marks_trace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    _script(
        monkeypatch,
        tmp_path,
        "escape",
        [
            {
                "writes": {"src/calc.py": "def add(a, b): return a + b\n", "README.md": "sneaky\n"},
                "response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: edited",
            }
        ],
    )
    coder = agent("fake", "fake-worker", allow=["src/calc.py"])
    original = (repo / "src" / "calc.py").read_text(encoding="utf-8")

    ctx = flow(repo, state_dir=state, auto_revert_on_gate_fail=True)
    escaped = ctx.run(coder, "Fix add()", stage="escape")
    assert escaped.gate_passed is False and escaped.ok is False
    assert escaped.state == "reverted"
    assert any("README.md" in v for v in escaped.raw["last_round"]["gate"]["violations"])
    assert not (repo / "README.md").exists()
    assert (repo / "src" / "calc.py").read_text(encoding="utf-8") == original
    assert ctx.store.load_job(escaped.job_id)["state"] == "reverted"
    assert ctx.trace[0]["auto_reverted"] is True and ctx.trace[0]["state"] == "reverted"
    assert escaped.raw["revert"]["reason"] == "flow auto-revert after gate failure"

    _script(
        monkeypatch,
        tmp_path,
        "escape_again",
        [{"writes": {"README.md": "sneaky\n"}, "response": "Done.\nRELAY_STATUS: DONE"}],
    )
    strict = flow(repo, state_dir=state).run(coder, "Fix again", stage="escape")
    assert strict.state == "gate_failed" and (repo / "README.md").exists()
    assert "auto_reverted" not in strict.ctx.trace[0]


def test_parallel_readonly_runs_concurrently_and_preserves_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    barrier = threading.Barrier(3, timeout=15)

    def router(prompt: str) -> dict[str, Any]:
        barrier.wait()  # BrokenBarrierError unless all three rounds run concurrently
        name = next(n for n in ("alpha", "beta", "gamma") if n in prompt)
        return {"expect_role": "readonly", "response": f"Read {name}.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: saw {name}"}

    _install_router(monkeypatch, router)
    reader = agent("fake", "fake-worker", role="readonly")
    ctx = flow(repo, state_dir=state)
    tasks = [("c", reader, "gamma"), ("a", reader, "alpha"), ("b", reader, "beta")]

    results = ctx.parallel(tasks, max_workers=3)

    assert [r.summary for r in results] == ["saw gamma", "saw alpha", "saw beta"]
    assert all(r.ok and r.state == "completed" and r.status == "DONE" for r in results)
    assert len({r.job_id for r in results}) == 3
    assert sorted(e["stage"] for e in ctx.trace) == ["parallel:a", "parallel:b", "parallel:c"]
    assert ctx.summary()["total_steps"] == 3 and ctx.summary()["all_gates_passed"] is True


def test_parallel_workers_need_worktrees_before_any_round_launches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("start_job must not launch when the parallel guard fails")

    original_start = flow_mod.start_job
    monkeypatch.setattr(flow_mod, "start_job", boom)
    coder = agent("fake", "fake-worker", allow=["src/calc.py"])
    ctx = flow(repo, state_dir=state)
    with pytest.raises(RelayError) as exc:
        ctx.parallel([("w1", coder, "a"), ("ro", coder.with_(role="readonly"), "b"), ("w2", coder, "c")])
    assert exc.value.code == "flow_parallel_worktree_required"
    assert exc.value.details["tasks"] == ["w1", "w2"]
    assert ctx.trace == [] and ctx.store.list_jobs() == []

    monkeypatch.setattr(flow_mod, "start_job", original_start)
    _script(
        monkeypatch,
        tmp_path,
        "wt",
        {"writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"}, "response": "Done.\nRELAY_STATUS: DONE"},
    )
    writer = coder.with_(worktree=True)
    isolated = flow(repo, state_dir=state).parallel([("w1", writer, "a"), ("w2", writer, "b")], stage="fanout")
    assert [r.ok for r in isolated] == [True, True]
    assert all(r.worktree_path and Path(r.worktree_path).is_dir() and r.patch_path for r in isolated)
    assert len({r.worktree_path for r in isolated}) == 2
    assert (repo / "src" / "calc.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a - b\n"
    for res in isolated:
        assert res.accept()["acceptance"]["worktree_removed"] is True
        assert not Path(res.worktree_path).exists()


def test_synthesize_forces_readonly_voters_and_feeds_synth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    seen: list[str] = []

    def router(prompt: str) -> dict[str, Any]:
        if "## Independent Responses (2)" in prompt:
            return {"expect_role": "readonly", "response": "Merged.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: merged answer"}
        return {"expect_role": "readonly", "response": "Opinion.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: vote"}

    _install_router(monkeypatch, router, seen)
    voter = agent("fake", "fake-worker")  # worker specs without allow/worktree must still vote safely
    synthesizer = agent("fake", "fake-reviewer")
    ctx = flow(repo, state_dir=state)

    votes, synthesis = ctx.synthesize(
        "Is the API tiny?", agents=[voter, voter.with_(model="fake-reviewer")], synthesizer=synthesizer
    )

    assert len(votes) == 2 and all(v.ok and v.state == "completed" for v in votes)
    assert all(v.raw["role"] == "readonly" for v in votes)
    assert sorted(e["stage"] for e in ctx.trace[:2]) == ["synthesize:vote:voter-1", "synthesize:vote:voter-2"]
    assert synthesis.ok and synthesis.summary == "merged answer" and synthesis.stage == "synthesize:final"
    synth_prompt = next(p for p in seen if "## Independent Responses (2)" in p)
    assert "Is the API tiny?\n\n---\n## Independent Responses (2)" in synth_prompt
    assert "### Response 1 [fake/fake-worker]" in synth_prompt and "### Response 2 [fake/fake-reviewer]" in synth_prompt
    assert synth_prompt.count("Opinion.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: vote") == 2
    assert ctx.summary()["total_steps"] == 3


def test_cycle_drives_verify_review_fix_round_to_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    _script(
        monkeypatch,
        tmp_path,
        "cycle",
        [
            {
                "session_id": "sess-cycle",
                "writes": {"src/calc.py": "def add(a, b):\n    return a + b\n"},
                "response": "Fixed.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: fixed operator",
                "duration_ms": 10,
            },
            {"expect_role": "reviewer", "duration_ms": 2, "response": "P1: missing docstring.\nREVIEW_VERDICT: FAIL\nREVIEW_SUMMARY: needs docstring"},
            {"expect_resume": True, "duration_ms": 3, "writes": {"src/calc.py": 'def add(a, b):\n    """Add."""\n    return a + b\n'}, "response": "Added.\nRELAY_STATUS: DONE"},
            {"expect_role": "reviewer", "duration_ms": 4, "response": "Clean.\nREVIEW_VERDICT: PASS\nREVIEW_SUMMARY: approved"},
        ],
    )
    coder = agent(
        "fake", "fake-worker", allow=["src/calc.py"], verify_cmds=[f'"{sys.executable}" --version'], enforce_verify=True
    )
    reviewer = agent("fake", "fake-reviewer", role="readonly")
    ctx = flow(repo, state_dir=state)

    result = ctx.cycle(coder, "Fix add()", reviewer=reviewer, max_fix_rounds=1, job_id="flow-cycle")

    assert result.job_id == "flow-cycle" and result.state == "ready_for_final_review"
    assert result.status == "PASS" and result.summary == "approved" and result.ok is True
    assert result.raw["rounds_count"] == 4 and result.touched_files == ["src/calc.py"]
    assert result.raw["last_verify"]["passed"] is True
    assert ctx.trace[0]["kind"] == "cycle" and ctx.trace[0]["role"] == "reviewer" and ctx.trace[0]["duration_ms"] == 19
    assert result.accept("approved")["state"] == "accepted"


def test_mermaid_diagram_and_summary_are_valid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo, state = tmp_path / "repo", tmp_path / "state"
    _init_repo(repo)
    _script(
        monkeypatch,
        tmp_path,
        "mermaid",
        [
            {"response": "Read.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: read-only ok"},
            {"writes": {"README.md": "nope\n"}, "response": "Done.\nRELAY_STATUS: DONE"},
        ],
    )
    ctx = flow(repo, state_dir=state)
    assert ctx.to_mermaid() == "flowchart TD\n"
    assert ctx.summary() == {"total_steps": 0, "all_gates_passed": True, "total_duration_ms": 0, "trace": []}

    ctx.run(agent("fake", "fake-worker", role="readonly"), "Inspect (src) #1", stage="inspect (ro)")
    ctx.run(agent("fake", "fake-worker", allow=["src/calc.py"]), "Fix", stage="fix [w]")

    diagram = ctx.to_mermaid()
    assert diagram.startswith("flowchart TD\n")
    assert '<' not in diagram and "<br" not in diagram
    assert 'n0["inspect (ro) (run) fake/fake-worker: completed [gate:PASS]"]' in diagram
    assert 'n1["fix [w] (run) fake/fake-worker: gate_failed [gate:FAIL]"]' in diagram
    assert "n0 --> n1" in diagram
    node_lines = [ln for ln in diagram.splitlines() if ln.strip().startswith("n") and "-->" not in ln]
    assert len(node_lines) == 2
    for line in node_lines:
        assert re.fullmatch(r'\s+n\d+\["[^"]+"\]', line), line

    summary = ctx.summary()
    assert summary["total_steps"] == 2 and summary["all_gates_passed"] is False
    assert summary["total_duration_ms"] == 24
    assert [e["state"] for e in summary["trace"]] == ["completed", "gate_failed"]
    assert set(summary["trace"][0]) == {
        "stage", "kind", "job_id", "backend", "model", "role", "state", "gate_passed", "duration_ms", "touched_files",
    }
    assert summary["trace"][1]["touched_files"] == ["README.md"]


def test_jobstore_is_reused_and_shared_state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _init_repo(repo)
    ctx = flow(repo, state_dir=tmp_path / "state")
    assert isinstance(ctx.store, JobStore) and ctx.store.root == (tmp_path / "state").resolve()
    assert ctx.quiet is True and ctx.auto_revert_on_gate_fail is False and ctx.cwd == repo
    ctx.run(agent("fake", "fake-worker", role="readonly"), "ping", timeout=5, effort="low")
    assert ctx.store.list_jobs()[0]["effort"] == "low"


@pytest.mark.parametrize(
    "state",
    ["verify_failed", "need_input", "review_failed", "budget_exceeded", "changes_requested", "waiting_approval"],
)
def test_non_ok_states_with_passing_gate_fail_result_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    calls: list[str] = []

    def fake_start_job(*_args: Any, brief: str, job_id: str | None = None, **_kwargs: Any) -> dict[str, Any]:
        calls.append(brief)
        return {
            "job_id": job_id or f"job-{len(calls)}",
            "state": state,
            "backend": "fake",
            "model": "fake-worker",
            "role": "worker",
            "touched_files": [],
            "last_round": {
                "kind": "run",
                "backend": "fake",
                "model": "fake-worker",
                "role": "worker",
                "duration_ms": 1,
                "parsed": {"status": "DONE", "summary": state},
                "gate": {"passed": True},
            },
        }

    monkeypatch.setattr(flow_mod, "start_job", fake_start_job)
    state_dir = tmp_path / "state"
    worker = agent("fake", "fake-worker")

    with flow(tmp_path, state_dir=state_dir, flow_id="non-ok-flow") as ctx:
        result = ctx.run(worker, "A", stage="A")
        assert result.state == state and result.gate_passed is True and result.ok is False

    checkpoint = json.loads((state_dir / "flows" / "non-ok-flow" / "flow.json").read_text(encoding="utf-8"))
    assert "A" not in checkpoint["completed_stages"]
    assert checkpoint["trace"][0]["stage"] == "A"

    with flow(tmp_path, state_dir=state_dir, resume_from="non-ok-flow") as ctx:
        rerun = ctx.run(worker, "A", stage="A")
    assert calls == ["A", "A"] and rerun.state == state and rerun.ok is False
