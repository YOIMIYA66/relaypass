"""Guardrailed workflow primitives: typed step handles over runner jobs, parallel fan-out, voting, and tracing."""

from __future__ import annotations

import concurrent.futures
import dataclasses
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence, TextIO

from . import flow_approval
from .core import DEFAULT_TIMEOUT_SECONDS, RelayError, utc_now
from .events import EventEmitter, load_flow_checkpoint, make_flow_id, save_flow_checkpoint, validate_flow_id
from .flow_worktree import prepare_shared_worktree, shared_worktree_checkpoint_fields
from .runner import TERMINAL_STATES, accept_job, reply_job, revert_job, review_job, run_cycle, start_job
from .store import JobStore

_NOT_OK_STATES = frozenset("error failed errored aborted gate_failed blocked cancelling cancelled verify_failed review_failed budget_exceeded need_input changes_requested revert_incomplete waiting_approval".split())
_SEQUENCE_FIELDS = frozenset({"allow", "deny", "audit_logs", "verify_cmds"})
_WORKTREE_ATTEMPTS = 4


def _string_tuple(value: Sequence[str] | None) -> tuple[str, ...]:
    if not value:
        return ()
    return (value,) if isinstance(value, str) else tuple(value)


def _stage_succeeded(stage: str, record: dict[str, Any]) -> bool:
    return bool(stage) and bool(record.get("gate_passed")) and record.get("state") not in _NOT_OK_STATES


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
    block_secrets: bool = False
    max_files_changed: int | None = None
    max_diff_lines: int | None = None
    resume_reviewer: bool | None = None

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
    block_secrets: bool = False, max_files_changed: int | None = None,
    max_diff_lines: int | None = None, resume_reviewer: bool | None = None,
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
        block_secrets=block_secrets, max_files_changed=max_files_changed,
        max_diff_lines=max_diff_lines, resume_reviewer=resume_reviewer,
    )

def _read_response(last_round: dict[str, Any], fallback: str) -> str:
    path = last_round.get("response_path")
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8", errors="replace")
    return fallback


def _to_result(ctx: "FlowContext", stage: str, payload: dict[str, Any]) -> "StepResult":
    last = payload.get("last_round") or {}
    review = payload.get("last_review") if last.get("kind") in ("review", "review_clarify") else None
    if review:
        status = str(review.get("verdict") or "")
        summary = str(review.get("summary") or "")
        gate_passed = bool(review.get("gate_passed"))
        response_source = (
            {"response_path": review.get("report_path")} if last.get("kind") == "review_clarify" and review.get("report_path") else last
        )
    else:
        parsed = last.get("parsed") or {}
        status = str(parsed.get("status") or "")
        summary = str(parsed.get("summary") or "")
        gate_passed = bool((last.get("gate") or {}).get("passed"))
        response_source = last
    return StepResult(
        job_id=str(payload["job_id"]), state=str(payload.get("state") or ""),
        status=status,
        summary=summary,
        response_text=_read_response(response_source, summary),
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
            ctx.store, job_id=self.job_id,
            reviewer_backend=reviewer.backend, reviewer_model=reviewer.model, reviewer_effort=reviewer.effort,
            quiet=ctx.quiet, timeout=timeout or DEFAULT_TIMEOUT_SECONDS,
            binary=reviewer.binary, resume_reviewer=reviewer.resume_reviewer,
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
    flow_id: str | None = None
    resume_from: str | None = None
    persist: bool = False
    event_stream: TextIO | None = field(default=None, repr=False, compare=False)
    on_event: Callable[[dict[str, Any]], None] | None = field(default=None, repr=False, compare=False)
    ansi_progress: bool = False
    shared_worktree: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    _resumed_stages: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False, compare=False)
    _completed_stages: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False, compare=False)
    _pending_approvals: dict[str, str] = field(default_factory=dict, init=False, repr=False, compare=False)
    _status: str = field(init=False, default="running", repr=False, compare=False)
    source_cwd: Path = field(init=False, repr=False, compare=False)
    shared_worktree_path: Path | None = field(init=False, default=None, repr=False, compare=False)
    _shared_worktree_base_head: str | None = field(init=False, default=None, repr=False, compare=False)
    _created_at: str = field(init=False, repr=False, compare=False)
    _emitter: EventEmitter = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.flow_id is not None:
            validate_flow_id(self.flow_id)
        self.source_cwd = self.cwd.resolve()
        previous: dict[str, Any] = {}
        if self.resume_from is not None:
            previous = load_flow_checkpoint(self.store.root, self.resume_from)
        if previous.get("shared_worktree"):
            self.shared_worktree = True
        self.persist = self.persist or self.flow_id is not None or self.resume_from is not None or self.shared_worktree
        if self.persist and self.flow_id is None:
            self.flow_id = self.resume_from or make_flow_id()
        if self.flow_id is not None:
            validate_flow_id(self.flow_id)
        if self.shared_worktree and self.flow_id is not None:
            wt_path, base_head = prepare_shared_worktree(
                self.store, self.source_cwd, self.flow_id, previous, attempts=_WORKTREE_ATTEMPTS
            )
            self.shared_worktree_path = wt_path
            self._shared_worktree_base_head = base_head
            self.cwd = wt_path
        self._resumed_stages = {k: dict(v) for k, v in previous.get("completed_stages", {}).items()}
        self._completed_stages = {k: dict(v) for k, v in self._resumed_stages.items()}
        self._pending_approvals, self._status = flow_approval.load_checkpoint_state(previous)
        self._created_at = str(previous.get("created_at") or utc_now())
        self._emitter = EventEmitter(stream=self.event_stream, on_event=self.on_event, ansi_progress=self.ansi_progress)
        started: dict[str, Any] = {"flow_id": self.flow_id, "cwd": str(self.cwd), "resumed_from": self.resume_from}
        if self.shared_worktree:
            started.update(
                shared_worktree=True,
                source_cwd=str(self.source_cwd),
                shared_worktree_path=str(self.shared_worktree_path),
            )
        self._emit("flow_started", **started)

    def __enter__(self) -> "FlowContext":
        return self

    def __exit__(self, exc_type: Any = None, *_exc: Any) -> None:
        paused = flow_approval.finalize_exit(self, exc_type)
        with self._lock:
            self._persist_locked()
        if paused:
            return
        summary = self.summary()
        summary.setdefault("flow_id", self.flow_id)
        self._emit("flow_completed", **summary)

    def _emit(self, event_type: str, **fields: Any) -> None:
        self._emitter.emit(event_type, **fields)

    def await_approval(self, step_id: str, *, summary: str | None = None, action: str = "flow_step",
                       thread_id: str | None = None, job_id: str | None = None) -> None:
        flow_approval.await_step_approval(self, step_id, summary=summary, action=action, thread_id=thread_id, job_id=job_id)

    def _persist_locked(self) -> None:
        if not self.persist or self.flow_id is None:
            return
        checkpoint = {
            "flow_id": self.flow_id, "cwd": str(self.cwd.resolve()),
            "created_at": self._created_at, "updated_at": utc_now(),
            "resumed_from": self.resume_from,
            "completed_stages": self._completed_stages,
            "trace": self.trace,
            **flow_approval.checkpoint_fields(self._status, self._pending_approvals),
            **shared_worktree_checkpoint_fields(
                self.shared_worktree, self.source_cwd, self.shared_worktree_path, self._shared_worktree_base_head
            ),
        }
        save_flow_checkpoint(self.store.root, checkpoint)

    def _begin_step(self, stage: str, kind: str, job_id: str | None = None,
                    require_approval: bool = False, approval_summary: str | None = None) -> StepResult | None:
        resumed = self._resume_result(stage, kind)
        if resumed is None:
            if require_approval:
                self.await_approval(stage, summary=approval_summary)
            self._emit("step_started", flow_id=self.flow_id, stage=stage, kind=kind, job_id=job_id)
        return resumed

    def _resume_result(self, stage: str, kind: str) -> StepResult | None:
        record = self._resumed_stages.get(stage)
        if record is None or not _stage_succeeded(stage, record):
            return None
        result = StepResult(
            job_id=str(record.get("job_id") or ""),
            state=str(record.get("state") or ""), status=str(record.get("status") or ""),
            summary=str(record.get("summary") or ""),
            response_text=(
                str(record["response_text"])
                if "response_text" in record and record["response_text"] is not None
                else str(record.get("summary") or "")
            ),
            touched_files=list(record.get("touched_files") or []), gate_passed=bool(record.get("gate_passed")),
            patch_path=record.get("patch_path"),
            worktree_path=record.get("worktree_path"),
            raw=dict(record.get("raw") or {}),
            ctx=self,
            stage=stage,
        )
        entry = {
            "stage": stage, "kind": kind, "job_id": result.job_id, "state": result.state,
            "gate_passed": result.gate_passed, "duration_ms": 0,
            "touched_files": list(result.touched_files), "resumed": True,
        }
        with self._lock:
            self.trace.append(entry)
            self._persist_locked()
        self._emit(
            "step_skipped_resumed",
            flow_id=self.flow_id,
            stage=stage,
            kind=kind,
            job_id=result.job_id,
            resumed=True,
        )
        return result

    def _record_failure(self, stage: str, kind: str, exc: Exception, job_id: str | None) -> None:
        entry = {
            "stage": stage, "kind": kind, "job_id": job_id or "", "state": "error",
            "gate_passed": False, "duration_ms": 0, "touched_files": [], "error": str(exc),
        }
        with self._lock:
            self.trace.append(entry)
            self._persist_locked()
        self._emit(
            "step_failed", flow_id=self.flow_id, stage=stage, kind=kind, job_id=job_id, state="error", error=str(exc)
        )

    def _emit_result(self, result: StepResult, kind: str) -> None:
        self._emit(
            "step_completed" if result.ok else "step_failed",
            flow_id=self.flow_id,
            stage=result.stage,
            kind=kind,
            job_id=result.job_id,
            state=result.state,
            status=result.status,
            gate_passed=result.gate_passed,
        )

    def run(self, spec: AgentSpec, prompt: str, *, stage: str = "", job_id: str | None = None,
            require_approval: bool = False, approval_summary: str | None = None, **overrides: Any) -> StepResult:
        """Start a gated job for `spec`; per-call `overrides` are applied via `AgentSpec.with_`."""
        eff = spec.with_(**overrides)
        return self._start(eff, prompt, stage or eff.role, job_id, require_approval=require_approval, approval_summary=approval_summary)

    def _start(self, eff: AgentSpec, prompt: str, stage: str, job_id: str | None = None, *,
               require_approval: bool = False, approval_summary: str | None = None) -> StepResult:
        resumed = self._begin_step(stage, "run", job_id, require_approval, approval_summary)
        if resumed is not None:
            return resumed
        use_worktree = eff.worktree and not self.shared_worktree
        attempts = _WORKTREE_ATTEMPTS if use_worktree else 1
        try:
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
                        use_worktree=use_worktree,
                        quiet=self.quiet,
                        timeout=eff.timeout,
                        binary=eff.binary,
                        max_files_changed=eff.max_files_changed, max_diff_lines=eff.max_diff_lines,
                        block_secrets=eff.block_secrets,
                    )
                    break
                except RelayError as exc:
                    # Concurrent `git worktree add` intermittently fails on Windows before any job state exists; it is transient.
                    if exc.code != "worktree_create_failed" or attempt + 1 >= attempts:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        except Exception as exc:
            self._record_failure(stage, "run", exc, job_id)
            raise
        result = self._finish(stage, "run", payload)
        self._emit_result(result, "run")
        return result

    def _finish(self, stage: str, kind: str, payload: dict[str, Any], **extra: Any) -> StepResult:
        result = _to_result(self, stage, payload)
        last = payload.get("last_round") or {}
        role = last.get("role") or ("reviewer" if last.get("kind") == "review" else payload.get("role"))
        entry: dict[str, Any] = {
            "stage": stage, "kind": kind,
            "job_id": result.job_id, "role": role,
            "backend": last.get("backend") or payload.get("backend"),
            "model": last.get("model") or payload.get("model"),
            "state": result.state, "gate_passed": result.gate_passed,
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
            if kind in ("run", "cycle", "reply") and _stage_succeeded(
                stage, {"gate_passed": result.gate_passed, "state": result.state}
            ):
                self._completed_stages[stage] = {
                    "job_id": result.job_id,
                    "kind": kind,
                    "state": result.state,
                    "status": result.status,
                    "summary": result.summary,
                    "response_text": result.response_text,
                    "touched_files": list(result.touched_files),
                    "gate_passed": result.gate_passed,
                    "patch_path": result.patch_path,
                    "worktree_path": result.worktree_path,
                    "raw": result.raw,
                }
                self._pending_approvals.pop(stage, None)
            self._persist_locked()
        return result

    def _guard_parallel_writers(self, tasks: Sequence[tuple[str, AgentSpec, str]]) -> None:
        if self.shared_worktree:
            writers = [name for name, spec, _ in tasks if spec.role == "worker"]
        else:
            writers = [name for name, spec, _ in tasks if spec.role == "worker" and not spec.worktree]
        if len(writers) > 1:
            if self.shared_worktree:
                message = f"Parallel worker tasks {writers} cannot share one worktree {self.cwd} concurrently"
            else:
                message = (
                    f"Parallel worker tasks {writers} would write the same cwd {self.cwd} without worktree=True; "
                    "set worktree=True on every writer or keep a single non-worktree writer"
                )
            raise RelayError(
                "flow_parallel_worktree_required",
                message,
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
        reviewers: Sequence[AgentSpec] | None = None,
        max_fix_rounds: int = 1,
        stage: str = "cycle",
        job_id: str | None = None,
        worktree: bool | None = None,
        require_approval: bool = False, approval_summary: str | None = None,
    ) -> StepResult:
        """Delegate to runner.run_cycle: gated worker, verify gate, zero-context review, bounded rework."""
        resumed = self._begin_step(stage, "cycle", job_id, require_approval, approval_summary)
        if resumed is not None:
            return resumed
        reviewer_specs = (
            [
                {"backend": r.backend, "model": r.model, "effort": r.effort, "binary": r.binary}
                for r in reviewers
            ]
            if reviewers is not None
            else None
        )
        try:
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
                reviewers=reviewer_specs,
                job_id=job_id,
                allow_globs=list(worker.allow),
                deny_globs=list(worker.deny),
                audit_logs=list(worker.audit_logs),
                verify_cmds=list(worker.verify_cmds),
                forbid_commit=worker.forbid_commit,
                allow_non_git=worker.allow_non_git,
                enforce_verify=worker.enforce_verify,
                review=reviewer is not None or bool(reviewers),
                use_worktree=(False if self.shared_worktree else worker.worktree) if worktree is None else worktree,
                quiet=self.quiet,
                max_fix_rounds=max_fix_rounds,
                timeout=worker.timeout,
                worker_binary=worker.binary,
                reviewer_binary=reviewer.binary if reviewer else None,
                max_files_changed=worker.max_files_changed, max_diff_lines=worker.max_diff_lines,
                block_secrets=worker.block_secrets,
                resume_reviewer=(reviewer.resume_reviewer if reviewer is not None and reviewer.resume_reviewer is not None
                                 else worker.resume_reviewer),
            )
            job = self.store.load_job(payload["job_id"])
        except Exception as exc:
            self._record_failure(stage, "cycle", exc, job_id)
            raise
        result = self._finish(stage, "cycle", {**payload, "rounds": job.get("rounds") or []})
        self._emit_result(result, "cycle")
        return result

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
        result: dict[str, Any] = {
            "total_steps": len(trace),
            "all_gates_passed": all(bool(entry.get("gate_passed")) for entry in trace),
            "total_duration_ms": sum(int(entry.get("duration_ms") or 0) for entry in trace),
            "trace": trace,
        }
        if self.flow_id is not None:
            result["flow_id"] = self.flow_id
        if self.shared_worktree:
            result["shared_worktree"] = True
            result["shared_worktree_path"] = str(self.shared_worktree_path) if self.shared_worktree_path else None
            result["source_cwd"] = str(self.source_cwd)
        return result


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
    cwd: Path | str,
    *,
    state_dir: Path | None = None,
    quiet: bool = True,
    auto_revert_on_gate_fail: bool = False,
    flow_id: str | None = None,
    resume_from: str | None = None,
    persist: bool = False,
    shared_worktree: bool = False,
    event_stream: TextIO | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    ansi_progress: bool = False,
) -> FlowContext:
    """Build a FlowContext bound to `cwd`; usable as a context manager."""
    return FlowContext(
        cwd=Path(cwd),
        store=JobStore(state_dir),
        quiet=quiet,
        auto_revert_on_gate_fail=auto_revert_on_gate_fail,
        flow_id=flow_id,
        resume_from=resume_from,
        persist=persist,
        shared_worktree=shared_worktree,
        event_stream=event_stream,
        on_event=on_event,
        ansi_progress=ansi_progress,
    )
