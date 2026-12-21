# relaypass.flow guide

`relaypass.flow` is the Python workflow layer on top of the relaypass runner. It gives you typed step handles over
gated jobs, parallel fan-out, independent voting, bounded worker/review cycles, checkpoint resume, and structured
event streaming — while every step still goes through the same mechanical gates as the CLI.

```python
from pathlib import Path

from relaypass.flow import agent, flow

reader = agent("claude", role="readonly")
with flow(Path("<path-to-workspace>"), state_dir=Path("<path-to-state-dir>")) as ctx:
    result = ctx.run(reader, "Summarize the module layout", stage="inspect")
    print(result.ok, result.summary)
```

Model arguments are passed straight through to the backend CLI, so use whatever model identifier that CLI accepts
(written as `<model>` in this guide).

## `agent(...)` — a reusable, guardrailed specification

```python
agent(
    backend: str,
    model: str | None = None,  # <model> override for the backend CLI
    *,
    effort=None,           # reasoning-effort override
    role="worker",         # "worker" or "readonly"
    binary=None,           # explicit CLI binary path/name
    timeout=900,           # per-turn timeout in seconds
    allow=(),              # globs the job may modify
    deny=(),               # globs the job must never read or modify
    audit_logs=(),         # protected files whose hash must not change
    forbid_commit=True,    # backend may not create commits
    worktree=False,        # run in an isolated git worktree
    allow_non_git=False,   # permit a non-git working directory
    verify_cmds=(),        # commands that must pass before acceptance
    enforce_verify=False,  # fail the gate when a verify command fails
    block_secrets=False,   # scan added lines for high-confidence secret patterns
    max_files_changed=None,# fail the gate if touched files exceed this count
    max_diff_lines=None,   # fail the gate if added+removed diff lines exceed this count
    resume_reviewer=None,  # override warm Stage 2 reviewer session resume
)
```

`agent()` returns a frozen `AgentSpec`, so every gate travels with the spec and cannot be mutated by a step.
Use `spec.with_(**overrides)` to derive a narrower copy (`allow`, `deny`, `audit_logs`, and `verify_cmds` are
normalized to tuples); an unknown field raises `TypeError`.

## `flow(...)` — a bound context

```python
flow(
    cwd: Path | str,
    *,
    state_dir: Path | None = None,   # job store root; defaults to the relaypass default state dir
    quiet=True,                       # suppress stderr progress updates
    auto_revert_on_gate_fail=False,   # revert a job automatically when its gate fails
    flow_id=None,                     # stable id for checkpointing/resume
    resume_from=None,                 # checkpoint id to resume
    persist=False,                    # force checkpointing without a flow_id
    event_stream=None,                # text stream receiving NDJSON events
    on_event=None,                    # callback receiving each event dict
    ansi_progress=False,              # single-line ANSI progress instead of NDJSON
    shared_worktree=False,            # reuse one isolated detached worktree across stages
)
```

`flow()` returns a `FlowContext` that can be used directly or as a context manager. Leaving the `with` block persists
the checkpoint and emits the final `flow_completed` event.

## Step primitives

| Method | Signature | Behavior |
| --- | --- | --- |
| `run` | `run(spec, prompt, *, stage="", job_id=None, **overrides)` | Starts one gated job. Per-call `overrides` are applied through `spec.with_`. `stage` defaults to the spec role. |
| `parallel` | `parallel(tasks, *, max_workers=4, stage="parallel")` | Runs independent `(name, spec, prompt)` tasks concurrently; results keep input order. Each task's stage is `f"{stage}:{name}"`. Workers are clamped to the store's `max_concurrent`. |
| `synthesize` | `synthesize(prompt, *, agents, synthesizer, stage="synthesize", max_workers=4)` | Collects independent read-only votes in parallel (stages `{stage}:vote:voter-N`), then feeds the merged prompt to `synthesizer` (stage `{stage}:final`). Returns `(votes, synthesis)`. |
| `cycle` | `cycle(worker, prompt, *, reviewer=None, reviewers=(), max_fix_rounds=1, stage="cycle", job_id=None, worktree=None)` | Delegates to the runner cycle: gated worker, verification gate, zero-context review (singular `reviewer` or parallel `reviewers=[...]`), and bounded rework rounds. When multiple reviewers run, blocking `P0`/`P1`/`P2` findings are merged and deduplicated before the fix round. |

In declarative `flow.toml` files (see `docs/schemas/flow-spec.schema.json`), you can also set `shared_worktree = true` under `[flow]` (reusing `<state-dir>/flows/<flow_id>/worktree` across sequential stages and resumes, while keeping parallel writers in the same layer fail-closed unless isolated), pass `{{ worktree_path }}` inside step prompt templates, and mark any step with `require_approval = true` (plus optional `approval_summary`) to pause idempotently in `waiting_approval` backed by `HubStore` until approved locally and resumed via `relaypass flows run --resume`.

Parallel writers are guarded: more than one `worker` task without `worktree=True` raises
`flow_parallel_worktree_required` **before** any round launches. Give every writer `worktree=True`, or keep a single
non-worktree writer.

### Referencing config profiles

An `[agents.<name>]` table may reference a named profile from `.relaypass.toml` or the global config with
`profile = "<name>"` instead of repeating backend, model, effort, and gate settings:

```toml
[agents.writer]
profile = "implementer"
model = "<model>"   # explicit keys override the profile
```

- Scalars (`backend`, `model`, `effort`, `timeout`, `forbid_commit`, `worktree`, `allow_non_git`,
  `enforce_verify`, `block_secrets`, `max_files_changed`, `max_diff_lines`) plus `allow` and `verify_cmds`:
  explicit `[agents.<name>]` keys override the profile; omitted keys inherit the profile value.
- `deny` and `audit_logs` are **unioned** (deduplicated, order-preserving) across the profile and the agent table,
  so referencing a profile can never silently drop protective rules.
- `role` and `resume_reviewer` are not profile keys; set them directly on the agent table.
- `backend` must resolve to a non-empty string from the profile or an explicit override. `relaypass flows run`
  resolves repo-local `.relaypass.toml` from `--cwd`, while `flows graph` and `relaypass validate` resolve it
  from the flow file's directory.

### `StepResult`

Every step returns a `StepResult` with `job_id`, `state`, `status`, `summary`, `response_text`, `touched_files`,
`gate_passed`, `patch_path`, `worktree_path`, `raw`, and `stage`.

- `result.ok` is `True` when the gate passed and the state is not `error`, `gate_failed`, `blocked`, or `cancelled`.
- `result.reply(message, timeout=None)` resumes the job in its native backend session.
- `result.review(reviewer, brief="", timeout=None)` runs a zero-context review (`brief` is a trace note only; the
  reviewer sees the job's stored brief).
- `result.accept(note="", keep_worktree=False)` and `result.revert(reason="")` finalize the job.
- A result detached from its context raises `flow_context_required`.

### Trace and summary

`ctx.trace` is an ordered list of entries: `stage`, `kind`, `job_id`, `state`, `gate_passed`, `duration_ms`, and
`touched_files` on every entry, plus `backend`, `model`, and `role` on executed steps, and `resumed`,
`auto_reverted`, or `error` when applicable.
`ctx.summary()` returns `total_steps`, `all_gates_passed`, `total_duration_ms`, the trace, and `flow_id` when the flow
is persisted. `ctx.to_mermaid()` renders the trace as a `flowchart TD` diagram with quoted, HTML-free node labels.

## Checkpoint and resume

Checkpointing is on whenever you pass `flow_id` or `resume_from` (or `persist=True`).

```python
from pathlib import Path

from relaypass.flow import agent, flow

workspace = Path("<path-to-workspace>")
state = Path("<path-to-state-dir>")
reader = agent("claude", role="readonly")
writer = agent("codex", allow=["docs/**"])

with flow(workspace, state_dir=state, flow_id="release-notes") as ctx:   # first run
    ctx.run(reader, "Draft the notes", stage="draft")
    ctx.run(writer, "Apply the notes", stage="apply")

with flow(workspace, state_dir=state, resume_from="release-notes") as ctx:  # resume
    ctx.run(reader, "Draft the notes", stage="draft")   # skipped from checkpoint
    ctx.run(writer, "Apply the notes", stage="apply")   # re-run
```

### Identifiers

- `flow_id` must match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`; anything else raises `invalid_flow_id`.
- When persisting without an explicit `flow_id`, relaypass reuses `resume_from` or generates
  `flow-<YYYYMMDDTHHMMSSZ>-<random hex>`.
- A resumed flow keeps the original `flow_id`, so the checkpoint is updated in place.

### Checkpoint path and schema

The checkpoint lives at `<state-dir>/flows/<flow_id>/flow.json` and is written atomically after every step and again
when the context exits:

| Field | Meaning |
| --- | --- |
| `flow_id` | Flow identifier (also the directory name). |
| `cwd` | Resolved workspace directory. |
| `created_at` / `updated_at` | UTC timestamps; `created_at` is preserved across resumes. |
| `resumed_from` | The checkpoint id this run resumed from, or `null` on a first run. |
| `completed_stages` | Stage name → recorded stage record (`job_id`, `kind`, `state`, `status`, `summary`, `response_text`, `touched_files`, `gate_passed`, `patch_path`, `worktree_path`, `raw`). |
| `trace` | Ordered trace entries, including resumed ones. |

A missing or corrupt checkpoint fails closed with `flow_not_found`.

### What is skipped and what is re-run

- Only results from `run`, `cycle`, and `reply` are recorded in `completed_stages`; a `review` result is not.
- On resume, a stage is **skipped** when its record exists *and* succeeded: `gate_passed` is true and the state is not
  one of `error`, `gate_failed`, `blocked`, `cancelled`, `verify_failed`, `review_failed`, `budget_exceeded`, or
  `need_input`. The stage returns a `StepResult` rebuilt from the checkpoint (same `job_id`, `summary`,
  `response_text`, `touched_files`), appends a trace entry with `resumed: True` and `duration_ms: 0`, and emits
  `step_skipped_resumed`.
- Every other stage — never recorded, recorded as failed, or missing from the checkpoint — is **re-run** with a new
  backend turn. Pass a fresh `job_id` if you need a stable identifier; reusing an existing job id raises `job_exists`.

## Event streaming

Pass `event_stream` to receive one compact NDJSON object per line, `on_event` to receive each event dict in-process, or
both. Emissions are serialized under a lock, so parallel steps never interleave a line.

```python
import sys

with flow(workspace, state_dir=state, event_stream=sys.stdout) as ctx:
    ctx.run(reader, "Inspect", stage="inspect")
```

### Event names

| Event | Emitted when | Fields beyond `ts` and `event` |
| --- | --- | --- |
| `flow_started` | The context is created | `flow_id`, `cwd`, `resumed_from` |
| `step_started` | A step begins a real backend turn | `flow_id`, `stage`, `kind`, `job_id` |
| `step_skipped_resumed` | A step is served from the checkpoint | `flow_id`, `stage`, `kind`, `job_id`, `resumed` |
| `step_completed` | A step finished and `result.ok` is true | `flow_id`, `stage`, `kind`, `job_id`, `state`, `status`, `gate_passed` |
| `step_failed` | A step finished without `ok`, or raised | `flow_id`, `stage`, `kind`, `job_id`, `state`, `status`, `gate_passed` — or `state: "error"` plus `error` when the step raised |
| `flow_completed` | The context exits | Summary fields: `total_steps`, `all_gates_passed`, `total_duration_ms`, `trace`, `flow_id` |

`kind` in events is `run` or `cycle` — only those two paths emit lifecycle events. `result.reply()` and
`result.review()` append trace entries with kind `reply` or `review` but emit no step events.

### ANSI progress

With `ansi_progress=True` the stream receives single-line progress instead of NDJSON — but only when the stream is a
TTY, `NO_COLOR` is unset, and `TERM` is not `dumb`. Each event rewrites one line as
`[relaypass] <event> <stage>`; only `flow_completed` and `step_failed` terminate the line.

## Managing checkpoints from the CLI

Inspect or clean persisted flow checkpoints under `<state-dir>/flows/` with `relaypass flows`:

```bash
relaypass flows list --limit 20 --pretty
relaypass flows show <flow_id> --pretty
relaypass flows prune --keep-last 20 --older-than-days 7 --dry-run --pretty
relaypass flows run examples/flow_pipeline.toml --dry-run --pretty
relaypass flows run examples/flow_pipeline.toml --cwd "<repo>" --stream-events
```

`flows prune` is fail-closed: it refuses symlinks or paths escaping `<state-dir>/flows/` and requires at least one of `--keep-last` or `--older-than-days`.

## Runnable example

[`examples/flow_resume.py`](../examples/flow_resume.py) runs fully offline against the built-in `fake` backend: a
first pass completes one stage and fails the next, then `resume_from` skips the completed stage and re-runs only the
failed one. Run it with `python examples/flow_resume.py`; importing it has no side effects.
