"""Declarative TOML workflow specifications with validated DAG execution."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TextIO

from . import flow_approval
from .config import resolve_config
from .core import RelayError
from .events import validate_flow_id
from .flow import AgentSpec, FlowContext, StepResult, agent, flow
from .store import JOB_ID_RE, JobStore

_FLOW_KEYS = frozenset({"id", "auto_revert_on_gate_fail", "quiet", "shared_worktree"})
_AGENT_KEYS = frozenset({
    "backend", "model", "effort", "role", "allow", "deny", "audit_logs", "verify_cmds",
    "enforce_verify", "worktree", "forbid_commit", "allow_non_git", "timeout",
    "block_secrets", "max_files_changed", "max_diff_lines", "resume_reviewer", "profile",
})
_COMMON_STEP_KEYS = frozenset({"id", "kind", "depends_on", "prompt", "require_approval", "approval_summary"})
_KIND_STEP_KEYS = {
    "run": _COMMON_STEP_KEYS | {"agent"},
    "cycle": _COMMON_STEP_KEYS | {"agent", "reviewer", "reviewers", "max_fix_rounds"},
    "synthesize": _COMMON_STEP_KEYS | {"agents", "synthesizer"},
}
_TEMPLATE_RE = re.compile(r"{{\s*steps\.([A-Za-z0-9][A-Za-z0-9._-]*)\.([A-Za-z_][A-Za-z0-9_]*)\s*}}")
_TEMPLATE_FIELDS = frozenset({"summary", "response_text", "job_id", "state"})
_WORKTREE_TEMPLATE_RE = re.compile(r"{{\s*worktree_path\s*}}")


@dataclass(frozen=True)
class StepSpec:
    id: str
    kind: str
    prompt: str
    agent: str | None = None
    reviewer: str | None = None
    reviewers: tuple[str, ...] = ()
    max_fix_rounds: int = 1
    agents: tuple[str, ...] = ()
    synthesizer: str | None = None
    depends_on: tuple[str, ...] = ()
    require_approval: bool = False
    approval_summary: str | None = None


@dataclass(frozen=True)
class FlowSpec:
    agents: dict[str, AgentSpec]
    steps: tuple[StepSpec, ...]
    id: str | None = None
    auto_revert_on_gate_fail: bool = False
    quiet: bool = True
    shared_worktree: bool = False


def _invalid(message: str, *, details: dict[str, Any] | None = None) -> RelayError:
    return RelayError("flow_spec_invalid", message, details=details)


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _invalid(f"{label} must be a table")
    return value


def _check_keys(data: dict[str, Any], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(str(key) for key in data if key not in allowed)
    if unknown:
        raise _invalid(f"Unknown {label} keys: {', '.join(unknown)}", details={"keys": unknown})


def _string(value: Any, label: str, *, non_empty: bool = False) -> str:
    if not isinstance(value, str) or (non_empty and not value.strip()):
        suffix = "non-empty " if non_empty else ""
        raise _invalid(f"{label} must be a {suffix}string")
    return value


def _bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise _invalid(f"{label} must be a boolean")
    return value


def _int(value: Any, label: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise _invalid(f"{label} must be an integer >= {minimum}")
    return value


def _strings(value: Any, label: str, *, non_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise _invalid(f"{label} must be a list of strings")
    if non_empty and not value:
        raise _invalid(f"{label} must not be empty")
    return tuple(value)


def _profile_settings(
    name: str, raw_profile: Any, *, config_cwd: Path | None, config_path: Path | None
) -> dict[str, Any]:
    label = f"agents.{name}"
    profile_name = _string(raw_profile, f"{label}.profile", non_empty=True)
    try:
        return resolve_config(cwd=config_cwd, profile=profile_name, config_path=config_path)["resolved"]
    except RelayError as exc:
        raise _invalid(exc.message, details={"profile": profile_name, "cause": exc.code}) from exc


def _parse_agent(
    name: str,
    raw: Any,
    *,
    config_cwd: Path | None = None,
    config_path: Path | None = None,
) -> AgentSpec:
    label = f"agents.{name}"
    data = _mapping(raw, label)
    _check_keys(data, _AGENT_KEYS, label)
    profile = (
        _profile_settings(name, data["profile"], config_cwd=config_cwd, config_path=config_path)
        if "profile" in data else None
    )

    def pick(key: str, default: Any) -> Any:
        if key in data:
            return data[key]
        if profile is not None and profile.get(key) is not None:
            return profile[key]
        return default

    def optional_string(key: str) -> str | None:
        if key in data:
            return _string(data[key], f"{label}.{key}")
        if profile is not None:
            value = profile.get(key)
            return value if value is None else _string(value, f"{label}.{key}")
        return None

    def optional_int(key: str) -> int | None:
        if key in data:
            return _int(data[key], f"{label}.{key}", minimum=1)
        if profile is not None and profile.get(key) is not None:
            return _int(profile[key], f"{label}.{key}", minimum=1)
        return None

    def inherited_list(key: str) -> tuple[str, ...]:
        if profile is not None and key not in data:
            return tuple(profile.get(key, []))
        return _strings(data.get(key, []), f"{label}.{key}")

    def union_list(key: str) -> tuple[str, ...]:
        explicit = _strings(data.get(key, []), f"{label}.{key}")
        if profile is None:
            return explicit
        return tuple(dict.fromkeys([*profile.get(key, []), *explicit]))

    if "backend" in data:
        backend_raw = data["backend"]
    else:
        backend_raw = profile.get("backend") if profile is not None else None
        if backend_raw is None:
            raise _invalid(f"{label}.backend is required")

    role = _string(data.get("role", "worker"), f"{label}.role")
    if role not in ("worker", "readonly"):
        raise _invalid(f"{label}.role must be 'worker' or 'readonly'")
    return agent(
        _string(backend_raw, f"{label}.backend", non_empty=True),
        optional_string("model"),
        effort=optional_string("effort"),
        role=role,
        timeout=_int(pick("timeout", 900), f"{label}.timeout", minimum=1),
        allow=inherited_list("allow"),
        deny=union_list("deny"),
        audit_logs=union_list("audit_logs"),
        verify_cmds=inherited_list("verify_cmds"),
        forbid_commit=_bool(pick("forbid_commit", True), f"{label}.forbid_commit"),
        worktree=_bool(pick("worktree", False), f"{label}.worktree"),
        allow_non_git=_bool(pick("allow_non_git", False), f"{label}.allow_non_git"),
        enforce_verify=_bool(pick("enforce_verify", False), f"{label}.enforce_verify"),
        block_secrets=_bool(pick("block_secrets", False), f"{label}.block_secrets"),
        max_files_changed=optional_int("max_files_changed"),
        max_diff_lines=optional_int("max_diff_lines"),
        resume_reviewer=(
            _bool(data["resume_reviewer"], f"{label}.resume_reviewer")
            if "resume_reviewer" in data else None
        ),
    )


def _parse_step(raw: Any, index: int) -> StepSpec:
    label = f"steps[{index}]"
    data = _mapping(raw, label)
    kind = _string(data.get("kind"), f"{label}.kind")
    if kind not in _KIND_STEP_KEYS:
        raise _invalid(f"{label}.kind must be run, cycle, or synthesize")
    _check_keys(data, _KIND_STEP_KEYS[kind], label)
    step_id = _string(data.get("id"), f"{label}.id", non_empty=True)
    if not JOB_ID_RE.fullmatch(step_id):
        raise _invalid(f"Invalid step id {step_id!r}; use [A-Za-z0-9._-]")
    prompt = _string(data.get("prompt"), f"{label}.prompt", non_empty=True)
    depends_on = tuple(dict.fromkeys(_strings(data.get("depends_on", []), f"{label}.depends_on")))
    require_approval = _bool(data.get("require_approval", False), f"{label}.require_approval")
    approval_summary = (
        _string(data["approval_summary"], f"{label}.approval_summary") if "approval_summary" in data else None
    )
    values: dict[str, Any] = {}
    if kind in ("run", "cycle"):
        values["agent"] = _string(data.get("agent"), f"{label}.agent", non_empty=True)
    if kind == "cycle":
        if "reviewer" in data and "reviewers" in data:
            raise _invalid(f"{label} cannot specify both 'reviewer' and 'reviewers'")
        if "reviewer" in data:
            values["reviewer"] = _string(data["reviewer"], f"{label}.reviewer", non_empty=True)
        if "reviewers" in data:
            values["reviewers"] = _strings(data["reviewers"], f"{label}.reviewers", non_empty=True)
        values["max_fix_rounds"] = _int(data.get("max_fix_rounds", 1), f"{label}.max_fix_rounds", minimum=0)
    if kind == "synthesize":
        values["agents"] = _strings(data.get("agents"), f"{label}.agents", non_empty=True)
        values["synthesizer"] = _string(data.get("synthesizer"), f"{label}.synthesizer", non_empty=True)
    return StepSpec(
        id=step_id, kind=kind, prompt=prompt, depends_on=depends_on,
        require_approval=require_approval, approval_summary=approval_summary, **values,
    )


def _validate_template(step: StepSpec) -> None:
    for match in _TEMPLATE_RE.finditer(step.prompt):
        upstream, field = match.groups()
        if field not in _TEMPLATE_FIELDS:
            raise _invalid(f"Step {step.id!r} uses unknown template field {field!r}")
        if upstream not in step.depends_on:
            raise _invalid(
                f"Step {step.id!r} references {upstream!r} without declaring it in depends_on"
            )
    remainder = _WORKTREE_TEMPLATE_RE.sub("", _TEMPLATE_RE.sub("", step.prompt))
    if "{{" in remainder or "}}" in remainder:
        raise _invalid(f"Step {step.id!r} contains an invalid steps template")


def parse_flow_spec(
    data: dict[str, Any], *, config_cwd: Path | None = None, config_path: Path | None = None
) -> FlowSpec:
    """Parse and validate a TOML-compatible dictionary; only agents referencing profiles read config files."""
    _check_keys(data, frozenset({"flow", "agents", "steps"}), "top-level")
    flow_data = _mapping(data.get("flow", {}), "flow")
    _check_keys(flow_data, _FLOW_KEYS, "flow")
    flow_id = _string(flow_data["id"], "flow.id", non_empty=True) if "id" in flow_data else None
    if flow_id is not None:
        try:
            validate_flow_id(flow_id)
        except RelayError as exc:
            raise _invalid(exc.message) from exc
    raw_agents = _mapping(data.get("agents"), "agents")
    if not raw_agents:
        raise _invalid("agents must declare at least one agent")
    agents = {
        name: _parse_agent(name, raw, config_cwd=config_cwd, config_path=config_path)
        for name, raw in raw_agents.items()
    }
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise _invalid("steps must be a non-empty array of tables")
    steps = tuple(_parse_step(raw, index) for index, raw in enumerate(raw_steps))
    step_ids = [step.id for step in steps]
    if len(set(step_ids)) != len(step_ids):
        raise _invalid("Step ids must be unique")
    known_steps = set(step_ids)
    for step in steps:
        for parent in step.depends_on:
            if parent not in known_steps:
                raise _invalid(f"Step {step.id!r} references unknown depends_on {parent!r}")
        agent_names = [name for name in (step.agent, step.reviewer, step.synthesizer) if name is not None]
        agent_names += list(step.agents) + list(step.reviewers)
        for name in agent_names:
            if name not in agents:
                raise _invalid(f"Step {step.id!r} references unknown agent {name!r}")
        if step.id in step.depends_on:
            raise _invalid(f"Step {step.id!r} cannot depend on itself")
        _validate_template(step)
    spec = FlowSpec(
        agents=agents,
        steps=steps,
        id=flow_id,
        auto_revert_on_gate_fail=_bool(
            flow_data.get("auto_revert_on_gate_fail", False), "flow.auto_revert_on_gate_fail"
        ),
        quiet=_bool(flow_data.get("quiet", True), "flow.quiet"),
        shared_worktree=_bool(flow_data.get("shared_worktree", False), "flow.shared_worktree"),
    )
    try:
        execution_layers(spec)
    except RelayError as exc:
        if exc.code == "flow_spec_cycle":
            raise _invalid(exc.message, details=exc.details) from exc
        raise
    return spec


def load_flow_spec(
    path: Path, *, config_cwd: Path | None = None, config_path: Path | None = None
) -> FlowSpec:
    """Load a UTF-8 TOML workflow, converting file and syntax failures to RelayError."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise _invalid(f"Cannot load flow specification {path}: {exc}", details={"path": str(path)}) from exc
    resolved_cwd = config_cwd if config_cwd is not None else path.resolve().parent
    return parse_flow_spec(data, config_cwd=resolved_cwd, config_path=config_path)


def execution_layers(spec: FlowSpec) -> list[list[StepSpec]]:
    """Return deterministic topological waves, preserving declaration order in each wave."""
    pending = list(spec.steps)
    completed: set[str] = set()
    layers: list[list[StepSpec]] = []
    while pending:
        layer = [step for step in pending if all(parent in completed for parent in step.depends_on)]
        if not layer:
            raise RelayError(
                "flow_spec_cycle",
                "Flow specification contains a dependency cycle",
                details={"steps": [step.id for step in pending]},
            )
        layers.append(layer)
        completed.update(step.id for step in layer)
        pending = [step for step in pending if step not in layer]
    return layers


def spec_to_mermaid(spec: FlowSpec) -> str:
    """Render the declared DAG without executing any agents."""
    lines = ["flowchart TD"]
    nodes = {step.id: f"n{index}" for index, step in enumerate(spec.steps)}
    for step in spec.steps:
        label = f"{step.id} ({step.kind})".replace('"', "'").replace("<", "").replace(">", "")
        lines.append(f'    {nodes[step.id]}["{label}"]')
    for step in spec.steps:
        for parent in step.depends_on:
            lines.append(f"    {nodes[parent]} --> {nodes[step.id]}")
    return "\n".join(lines) + "\n"


def _render_prompt(template: str, results: dict[str, StepResult], worktree_path: Path) -> str:
    """Interpolate declared upstream result fields into a step prompt."""
    def replace(match: re.Match[str]) -> str:
        step_id, field = match.groups()
        if field not in _TEMPLATE_FIELDS:
            raise _invalid(f"Unknown template field {field!r}")
        if step_id not in results:
            raise _invalid(f"Template step {step_id!r} has no available result")
        return str(getattr(results[step_id], field))

    rendered = _WORKTREE_TEMPLATE_RE.sub(lambda _match: str(worktree_path), template)
    rendered = _TEMPLATE_RE.sub(replace, rendered)
    remainder = _WORKTREE_TEMPLATE_RE.sub("", _TEMPLATE_RE.sub("", template))
    if "{{" in remainder or "}}" in remainder:
        raise _invalid("Invalid steps template")
    return rendered


def _step_agent(spec: FlowSpec, step: StepSpec) -> AgentSpec:
    assert step.agent is not None
    return spec.agents[step.agent]


def _execute_step(
    ctx: FlowContext, spec: FlowSpec, step: StepSpec, prompt: str, max_workers: int
) -> StepResult:
    if step.kind == "run":
        return ctx.run(_step_agent(spec, step), prompt, stage=step.id)
    if step.kind == "cycle":
        reviewer = spec.agents[step.reviewer] if step.reviewer is not None else None
        reviewers = [spec.agents[name] for name in step.reviewers] if step.reviewers else None
        return ctx.cycle(
            _step_agent(spec, step),
            prompt,
            reviewer=reviewer,
            reviewers=reviewers,
            max_fix_rounds=step.max_fix_rounds,
            stage=step.id,
        )
    assert step.synthesizer is not None
    _votes, result = ctx.synthesize(
        prompt,
        agents=[spec.agents[name] for name in step.agents],
        synthesizer=spec.agents[step.synthesizer],
        stage=step.id,
        max_workers=max_workers,
    )
    return result


def _step_stage(step: StepSpec, parallel: bool) -> str:
    if step.kind == "synthesize":
        return f"{step.id}:final"
    return f"parallel:{step.id}" if parallel else step.id


def _ensure_step_approval(ctx: FlowContext, step: StepSpec, stage: str) -> None:
    if not step.require_approval or flow_approval.is_stage_completed(ctx, stage):
        return
    ctx.await_approval(step.id, summary=step.approval_summary)


def _execute_layer(
    ctx: FlowContext, spec: FlowSpec, layer: list[StepSpec], results: dict[str, StepResult], max_workers: int
) -> dict[str, StepResult]:
    prompts = {step.id: _render_prompt(step.prompt, results, ctx.cwd) for step in layer}
    run_steps = [step for step in layer if step.kind == "run"]
    layer_results: dict[str, StepResult] = {}
    parallel_ids = {step.id for step in run_steps} if len(run_steps) > 1 else set()
    for step in layer:
        if step.id in parallel_ids:
            _ensure_step_approval(ctx, step, _step_stage(step, True))
    if parallel_ids:
        tasks = [(step.id, _step_agent(spec, step), prompts[step.id]) for step in run_steps]
        parallel_results = ctx.parallel(tasks, max_workers=max_workers, stage="parallel")
        layer_results.update(zip((step.id for step in run_steps), parallel_results, strict=True))
    for step in layer:
        if step.id not in parallel_ids:
            _ensure_step_approval(ctx, step, _step_stage(step, False))
            layer_results[step.id] = _execute_step(ctx, spec, step, prompts[step.id], max_workers)
    for step in layer:
        if step.require_approval and layer_results[step.id].ok:
            flow_approval.clear_step_approval(ctx, step.id)
    return layer_results


def _step_summary(result: StepResult) -> dict[str, Any]:
    return {
        "job_id": result.job_id,
        "state": result.state,
        "status": result.status,
        "ok": result.ok,
        "gate_passed": result.gate_passed,
        "summary": result.summary,
        "touched_files": list(result.touched_files),
    }


def run_flow_spec(
    spec: FlowSpec,
    *,
    cwd: Path,
    store: JobStore | None = None,
    state_dir: Path | None = None,
    flow_id: str | None = None,
    resume_from: str | None = None,
    dry_run: bool = False,
    event_stream: TextIO | None = None,
    ansi_progress: bool = False,
    max_workers: int = 4,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Execute a validated flow in topological waves, stopping after a failed wave."""
    effective_flow_id = flow_id or spec.id
    if effective_flow_id is not None:
        validate_flow_id(effective_flow_id)
    layers = execution_layers(spec)
    if dry_run:
        return {
            "dry_run": True,
            "flow_id": effective_flow_id,
            "layers": [[step.id for step in layer] for layer in layers],
            "steps": len(spec.steps),
            "mermaid": spec_to_mermaid(spec),
        }
    with flow(
        cwd,
        state_dir=store.root if store is not None else state_dir,
        flow_id=effective_flow_id,
        resume_from=resume_from,
        persist=True,
        quiet=spec.quiet,
        auto_revert_on_gate_fail=spec.auto_revert_on_gate_fail,
        shared_worktree=spec.shared_worktree,
        event_stream=event_stream,
        ansi_progress=ansi_progress,
        on_event=on_event,
    ) as ctx:
        if store is not None:
            ctx.store = store
        results: dict[str, StepResult] = {}
        for layer in layers:
            layer_results = _execute_layer(ctx, spec, layer, results, max_workers)
            results.update(layer_results)
            if any(not result.ok for result in layer_results.values()):
                break
        completed = [step.id for step in spec.steps if step.id in results and results[step.id].ok]
        failed = [step.id for step in spec.steps if step.id in results and not results[step.id].ok]
        outcome: dict[str, Any] = {
            "flow_id": ctx.flow_id,
            "ok": len(results) == len(spec.steps) and not failed,
            "completed_steps": completed,
            "failed_steps": failed,
            "steps": {step_id: _step_summary(result) for step_id, result in results.items()},
            "summary": ctx.summary(),
            "mermaid": ctx.to_mermaid(),
        }
        if ctx.shared_worktree and ctx.shared_worktree_path is not None:
            outcome["shared_worktree_path"] = str(ctx.shared_worktree_path)
        return outcome
