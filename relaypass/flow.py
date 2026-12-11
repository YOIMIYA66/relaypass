"""Guardrailed workflow primitives: typed step handles over runner jobs, parallel fan-out, voting, and tracing."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from .core import DEFAULT_TIMEOUT_SECONDS, RelayError
from .runner import TERMINAL_STATES, accept_job, reply_job, revert_job, review_job, run_cycle, start_job
from .store import JobStore

_NOT_OK_STATES = frozenset({"error", "gate_failed", "blocked", "cancelled"})
_SEQUENCE_FIELDS = frozenset({"allow", "deny", "audit_logs", "verify_cmds"})
_WORKTREE_ATTEMPTS = 4


def _string_tuple(value: Sequence[str] | None) -> tuple[str, ...]:
    if not value:
        return ()
    return (value,) if isinstance(value, str) else tuple(value)


@dataclass(frozen=True)
class AgentSpec:
    """Immutable, reusable Backend x Model specification carrying its own mechanical guardrails."""

    backend: str
    model: str | None = None
    effort: str | None = None
    role: str = "worker"
    binary: str | None = None
    timeout: int = DEFAULT_TIMEOUT_SECONDS
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    audit_logs: tuple[str, ...] = ()
    forbid_commit: bool = True
    worktree: bool = False
    allow_non_git: bool = False
    verify_cmds: tuple[str, ...] = ()
    enforce_verify: bool = False

    def with_(self, **overrides: Any) -> AgentSpec:
        """Return a copy with the given fields overridden (sequence fields are normalized to tuples)."""
        normalized: dict[str, Any] = {k: _string_tuple(v) if k in _SEQUENCE_FIELDS else v for k, v in overrides.items()}
        return dataclasses.replace(self, **normalized)


def agent(
    backend: str,
    model: str | None = None,
    *,
    effort: str | None = None,
    role: str = "worker",
    binary: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    allow: Sequence[str] = (),
    deny: Sequence[str] = (),
    audit_logs: Sequence[str] = (),
    forbid_commit: bool = True,
    worktree: bool = False,
    allow_non_git: bool = False,
    verify_cmds: Sequence[str] = (),
    enforce_verify: bool = False,
) -> AgentSpec:
    """Build a frozen AgentSpec; every gate travels with the spec and is enforced by the runner."""
    return AgentSpec(
        backend=backend,
        model=model,
        effort=effort,
        role=role,
        binary=binary,
        timeout=timeout,
        allow=_string_tuple(allow),
        deny=_string_tuple(deny),
        audit_logs=_string_tuple(audit_logs),
        forbid_commit=forbid_commit,
        worktree=worktree,
        allow_non_git=allow_non_git,
        verify_cmds=_string_tuple(verify_cmds),
        enforce_verify=enforce_verify,
    )

def _read_response(last_round: dict[str, Any], fallback: str) -> str:
    path = last_round.get("response_path")
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8", errors="replace")
    return fallback


def _to_result(ctx: "FlowContext", stage: str, payload: dict[str, Any]) -> "StepResult":
    last = payload.get("last_round") or {}
    review = payload.get("last_review") if last.get("kind") == "review" else None
    if review:
        status = str(review.get("verdict") or "")
        summary = str(review.get("summary") or "")
        gate_passed = bool(review.get("gate_passed"))
    else:
        parsed = last.get("parsed") or {}
        status = str(parsed.get("status") or "")
        summary = str(parsed.get("summary") or "")
        gate_passed = bool((last.get("gate") or {}).get("passed"))
    return StepResult(
        job_id=str(payload["job_id"]),
        state=str(payload.get("state") or ""),
        status=status,
        summary=summary,
        response_text=_read_response(last, summary),
        touched_files=list(payload.get("touched_files") or []),
        gate_passed=gate_passed,
        patch_path=payload.get("patch_path"),
        worktree_path=payload.get("worktree_path"),
        raw=payload,
        ctx=ctx,
        stage=stage,
    )


@dataclass
class StepResult:
    """Compact structured handle for one executed job; resumable through the owning FlowContext."""

    job_id: str
    state: str
    status: str
    summary: str
    response_text: str
    touched_files: list[str]
    gate_passed: bool
    patch_path: str | None
    worktree_path: str | None
    raw: dict[str, Any]
    ctx: "FlowContext | None" = field(default=None, repr=False, compare=False)
    stage: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.gate_passed) and self.state not in _NOT_OK_STATES

    def _require_context(self) -> "FlowContext":
        if self.ctx is None:
            raise RelayError("flow_context_required", "This step result is detached from its flow context")
        return self.ctx

    def reply(self, message: str, *, timeout: int | None = None) -> "StepResult":
        ctx = self._require_context()
        payload = reply_job(
            ctx.store,
            job_id=self.job_id,
            message=message,
            quiet=ctx.quiet,
            timeout=timeout or DEFAULT_TIMEOUT_SECONDS,
        )
        return ctx._finish(self.stage, "reply", payload)

    def review(self, reviewer: AgentSpec, *, brief: str = "", timeout: int | None = None) -> "StepResult":
        """Run a zero-context review; the reviewer sees the job's stored brief (`brief` is a trace note only)."""
        ctx = self._require_context()
        payload = review_job(
            ctx.store,
            job_id=self.job_id,
            reviewer_backend=reviewer.backend,
            reviewer_model=reviewer.model,
            reviewer_effort=reviewer.effort,
            quiet=ctx.quiet,
            timeout=timeout or DEFAULT_TIMEOUT_SECONDS,
            binary=reviewer.binary,
        )
        return ctx._finish(self.stage, "review", payload, **({"brief": brief} if brief else {}))

    def accept(self, note: str = "", *, keep_worktree: bool = False) -> dict[str, Any]:
        return accept_job(self._require_context().store, job_id=self.job_id, note=note, keep_worktree=keep_worktree)

    def revert(self, reason: str = "") -> dict[str, Any]:
        return revert_job(self._require_context().store, job_id=self.job_id, reason=reason)


def _duration_ms(payload: dict[str, Any]) -> int:
    rounds = payload.get("rounds") or ([payload["last_round"]] if payload.get("last_round") else [])
    return sum(int(r.get("duration_ms") or 0) for r in rounds)


def _mermaid_label(entry: dict[str, Any]) -> str:
    gate = "gate:PASS" if entry.get("gate_passed") else "gate:FAIL"
    reverted = " (auto-reverted)" if entry.get("auto_reverted") else ""
    label = (
        f"{entry.get('stage') or 'step'} ({entry.get('kind')}) {entry.get('backend')}/{entry.get('model')}: "
        f"{entry.get('state')} [{gate}]{reverted}"
    )
    return " ".join(label.split()).replace('"', "'").replace("#", "#35;")


@dataclass
class FlowContext:
    """Bound workspace + job store that executes AgentSpecs and records an ordered trace."""

    cwd: Path
    store: JobStore
    quiet: bool = True
    auto_revert_on_gate_fail: bool = False
    trace: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def __enter__(self) -> "FlowContext":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def run(
        self, spec: AgentSpec, prompt: str, *, stage: str = "", job_id: str | None = None, **overrides: Any
    ) -> StepResult:
        """Start a gated job for `spec`; per-call `overrides` are applied via `AgentSpec.with_`."""
        eff = spec.with_(**overrides)
        return self._start(eff, prompt, stage or eff.role, job_id)

    def _start(self, eff: AgentSpec, prompt: str, stage: str, job_id: str | None = None) -> StepResult:
        attempts = _WORKTREE_ATTEMPTS if eff.worktree else 1
        for attempt in range(attempts):
            try:
                payload = start_job(
                    self.store,
                    cwd=self.cwd,
                    brief=prompt,
                    backend=eff.backend,
                    role=eff.role,
                    model=eff.model,
                    effort=eff.effort,
                    job_id=job_id,
                    allow_globs=list(eff.allow),
                    deny_globs=list(eff.deny),
                    audit_logs=list(eff.audit_logs),
                    verify_cmds=list(eff.verify_cmds),
                    forbid_commit=eff.forbid_commit,
                    allow_non_git=eff.allow_non_git,
                    enforce_verify=eff.enforce_verify,
                    use_worktree=eff.worktree,
                    quiet=self.quiet,
                    timeout=eff.timeout,
                    binary=eff.binary,
                )
                break
            except RelayError as exc:
                # Concurrent `git worktree add` intermittently fails on Windows before any job state exists; it is transient.
                if exc.code != "worktree_create_failed" or attempt + 1 >= attempts:
                    raise
                time.sleep(0.01 * (attempt + 1))
        return self._finish(stage, "run", payload)

    def _finish(self, stage: str, kind: str, payload: dict[str, Any], **extra: Any) -> StepResult:
        result = _to_result(self, stage, payload)
        last = payload.get("last_round") or {}
        role = last.get("role") or ("reviewer" if last.get("kind") == "review" else payload.get("role"))
        entry: dict[str, Any] = {
            "stage": stage,
            "kind": kind,
            "job_id": result.job_id,
            "backend": last.get("backend") or payload.get("backend"),
            "model": last.get("model") or payload.get("model"),
            "role": role,
            "state": result.state,
            "gate_passed": result.gate_passed,
            "duration_ms": _duration_ms(payload),
            "touched_files": list(result.touched_files),
            **extra,
        }
        if self.auto_revert_on_gate_fail and not result.gate_passed and result.state not in TERMINAL_STATES:
            reverted = revert_job(self.store, job_id=result.job_id, reason="flow auto-revert after gate failure")
            result.state = str(reverted.get("state") or result.state)
            result.raw = {**result.raw, "revert": reverted.get("revert")}
            entry["state"] = result.state
            entry["auto_reverted"] = True
        with self._lock:
            self.trace.append(entry)
        return result

    def _guard_parallel_writers(self, tasks: Sequence[tuple[str, AgentSpec, str]]) -> None:
        writers = [name for name, spec, _ in tasks if spec.role == "worker" and not spec.worktree]
        if len(writers) > 1:
            raise RelayError(
                "flow_parallel_worktree_required",
                f"Parallel worker tasks {writers} would write the same cwd {self.cwd} without worktree=True; "
                "set worktree=True on every writer or keep a single non-worktree writer",
                details={"cwd": str(self.cwd), "tasks": writers},
            )

    def parallel(
        self, tasks: Sequence[tuple[str, AgentSpec, str]], *, max_workers: int = 4, stage: str = "parallel"
    ) -> list[StepResult]:
        """Run independent `(name, spec, prompt)` tasks concurrently; results keep input order."""
        self._guard_parallel_writers(tasks)
        workers = max(1, min(int(max_workers), self.store.max_concurrent))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._start, spec, prompt, f"{stage}:{name}") for name, spec, prompt in tasks]
            return [future.result() for future in futures]

    def synthesize(
        self,
        prompt: str,
        *,
        agents: Sequence[AgentSpec],
        synthesizer: AgentSpec,
        stage: str = "synthesize",
        max_workers: int = 4,
    ) -> tuple[list[StepResult], StepResult]:
        """Collect independent read-only votes in parallel, then feed them to `synthesizer`."""
        voters = [(f"voter-{i}", spec.with_(role="readonly"), prompt) for i, spec in enumerate(agents, start=1)]
        votes = self.parallel(voters, max_workers=max_workers, stage=f"{stage}:vote")
        merged = _format_votes(prompt, votes)
        return votes, self.run(synthesizer.with_(role="readonly"), merged, stage=f"{stage}:final")

    def cycle(
        self,
        worker: AgentSpec,
        prompt: str,
        *,
        reviewer: AgentSpec | None = None,
        max_fix_rounds: int = 1,
        stage: str = "cycle",
        job_id: str | None = None,
        worktree: bool | None = None,
    ) -> StepResult:
        """Delegate to runner.run_cycle: gated worker, verify gate, zero-context review, bounded rework."""
        payload = run_cycle(
            self.store,
            cwd=self.cwd,
            brief=prompt,
            backend=worker.backend,
            model=worker.model,
            effort=worker.effort,
            reviewer_backend=reviewer.backend if reviewer else None,
            reviewer_model=reviewer.model if reviewer else None,
            reviewer_effort=reviewer.effort if reviewer else None,
            job_id=job_id,
            allow_globs=list(worker.allow),
            deny_globs=list(worker.deny),
            audit_logs=list(worker.audit_logs),
            verify_cmds=list(worker.verify_cmds),
            forbid_commit=worker.forbid_commit,
            allow_non_git=worker.allow_non_git,
            enforce_verify=worker.enforce_verify,
            review=reviewer is not None,
            use_worktree=worker.worktree if worktree is None else worktree,
            quiet=self.quiet,
            max_fix_rounds=max_fix_rounds,
            timeout=worker.timeout,
            worker_binary=worker.binary,
            reviewer_binary=reviewer.binary if reviewer else None,
        )
        job = self.store.load_job(payload["job_id"])
        return self._finish(stage, "cycle", {**payload, "rounds": job.get("rounds") or []})

    def to_mermaid(self) -> str:
        """Render the trace as a valid `flowchart TD` with quoted, HTML-free node labels."""
        lines = ["flowchart TD"]
        prev = ""
        for index, entry in enumerate(self.trace):
            node = f"n{index}"
            lines.append(f'    {node}["{_mermaid_label(entry)}"]')
            if prev:
                lines.append(f"    {prev} --> {node}")
            prev = node
        return "\n".join(lines) + "\n"

    def summary(self) -> dict[str, Any]:
        with self._lock:
            trace = [dict(entry) for entry in self.trace]
        return {
            "total_steps": len(trace),
            "all_gates_passed": all(bool(entry.get("gate_passed")) for entry in trace),
            "total_duration_ms": sum(int(entry.get("duration_ms") or 0) for entry in trace),
            "trace": trace,
        }


def _format_votes(prompt: str, votes: Sequence[StepResult]) -> str:
    sections = [
        f"### Response {index} [{vote.raw.get('backend')}/{vote.raw.get('model')}] state={vote.state}\n"
        f"{(vote.response_text or vote.summary or '(no response)').strip()}"
        for index, vote in enumerate(votes, start=1)
    ]
    return (
        f"{prompt.strip()}\n\n---\n## Independent Responses ({len(sections)})\n\n"
        + "\n\n".join(sections)
        + "\n\nSynthesize one final answer from the independent responses above."
    )


def flow(
    cwd: Path | str, *, state_dir: Path | None = None, quiet: bool = True, auto_revert_on_gate_fail: bool = False
) -> FlowContext:
    """Build a FlowContext bound to `cwd`; usable as a context manager."""
    return FlowContext(
        cwd=Path(cwd),
        store=JobStore(state_dir),
        quiet=quiet,
        auto_revert_on_gate_fail=auto_revert_on_gate_fail,
    )
