# Shared Collaboration Hub, Local Approvals, and Workbench Snapshots

`relaypass` can run a shared local collaboration hub on top of one `--state-dir` so local stdio MCP agents and
remote Streamable HTTP MCP clients cooperate over the same threads, decisions, reviews, approvals, and job records.
The hub is local-first and zero-dependency: SQLite WAL state lives at `<state-dir>/hub.db`, while job execution
records and artifacts remain in the existing `JobStore` layout under the same state directory.

## Dual State Model

Two independent lifecycles are tracked side by side. Keeping them separate preserves information instead of forcing
one lossy state list, so an execution job can be `completed` while its collaboration thread is still
`waiting_approval` or `needs_revision`.

### Execution State (`JobStore`)

Owned by `JobStore` in `<state-dir>/jobs/<job-id>/job.json`:

- `queued`, `running`, `verifying`, `reviewing`, `fixing`
- `completed`, `failed`, `cancelled`, `aborted`

Execution state answers what the local worker/reviewer run is doing. Mechanical gates, round artifacts, and
`changes.patch` evidence live with the job record.

### Collaboration State (SQLite WAL)

Owned by `HubStore` in `<state-dir>/hub.db`:

- `open`, `planning`, `needs_context`, `waiting_decision`
- `waiting_approval`, `needs_revision`, `approved`, `closed`

Collaboration state answers what the multi-agent conversation needs next. A thread may link to a job with
`job_id`; the workbench snapshot joins both states for inspection without writing either one.

### Single Source of Truth Authority Matrix

| Data | Single Source of Truth | Storage |
| :--- | :--- | :--- |
| Job execution records | `JobStore` | `<state-dir>/jobs/<job-id>/job.json` |
| Raw execution logs and round artifacts | Filesystem | `<state-dir>/jobs/<job-id>/rounds/...` |
| Patches and diffs | Filesystem | `<state-dir>/jobs/<job-id>/changes.patch` |
| Threads, messages, decisions, external reviews, approvals, reservations | `HubStore` | `<state-dir>/hub.db` (SQLite WAL) |

`relaypass` never merges these stores into a shared writable record. Cross-store views are computed read-only and
labelled explicitly.

## Collaboration Hub and External Reviewer Tools

The Collaboration Hub and External Reviewer MCP surface exposes thirteen tools. Local clients reach them over stdio;
remote clients reach the same tools through the Streamable HTTP MCP transport on the same `--state-dir`.

| Tool | Purpose |
| :--- | :--- |
| `relaypass_thread_create` | Create a collaboration thread with goal, optional `job_id`, and `must_preserve` invariants. |
| `relaypass_thread_list` | List collaboration threads filtered by state, job, or cwd with bounded results. |
| `relaypass_thread_get` | Fetch one thread with message, pending decision, pending approval, and reservation counts plus decision and review details. |
| `relaypass_post_message` | Append a structured thread message (role, kind, recipient, artifact refs, optional idempotency key). |
| `relaypass_inbox` | Page through thread or global messages using a monotonic cursor. |
| `relaypass_request_decision` | Pause a thread in `waiting_decision` with a bounded context packet, diff excerpt, and options. |
| `relaypass_submit_decision` | Resolve a pending decision ticket with the chosen option, rationale, and `must_preserve` updates. |
| `relaypass_decisions` | Read one decision ticket or list decision tickets filtered by thread or status. |
| `relaypass_reserve_files` | Record an advisory time-bounded path reservation, report overlapping active reservations, and release by reservation ID. |
| `relaypass_approvals` | Inspect one local approval ticket or list approval tickets filtered by status, thread, or job. |
| `relaypass_submit_review` | Record a structured `PASS` or `CHANGES_REQUESTED` external review against a job. |
| `relaypass_request_revision` | Request blocking-only rework with explicit `must_preserve` invariants and prior findings. |
| `relaypass_approve` | Record explicit approval for a reviewed change set and advance the collaboration lifecycle. |

External reviews reuse blocking-only rework contracts: `PASS` is rejected while blocking findings remain, and rework
prompts target blocking defects only instead of advisory suggestions.

## Local Human-in-the-Loop Approval Gate

High-risk mutations requested by remote clients pause instead of executing immediately. Start the MCP server with
local approval enforcement:

```bash
relaypass mcp --require-approval --state-dir <state-dir>
```

When an action requires authorization, `relaypass` creates a pending approval ticket and moves the linked thread to
`WAITING_APPROVAL`. The caller observes a pending approval rather than a silent mutation. A local operator resolves
the ticket from the same `--state-dir`:

```bash
relaypass approve <id> --state-dir <state-dir> --by local_user --note "verified"
relaypass reject <id> --state-dir <state-dir> --by local_user --reason "needs tests"
```

- `approve` marks the ticket `approved`, records `decided_by` and `decision_note`, and moves a linked thread from
  `waiting_approval` to `approved` once no pending approvals remain.
- `reject` marks the ticket `rejected`, records the reason as the decision note, and moves a linked thread to
  `needs_revision`.
- Only `pending` tickets can be decided. Unknown IDs fail closed with `approval_not_found`; already decided tickets
  fail closed with `approval_not_pending`.

Use `relaypass hub approvals --status pending` to list the approval inbox before deciding.

## Hub Inspection CLI

All hub commands read and write the same state directory as `JobStore`:

```bash
relaypass hub status --state-dir <state-dir>
relaypass hub threads --state waiting_decision --job-id <job-id> --limit 50
relaypass hub approvals --status pending --thread-id <thread-id> --limit 50
relaypass hub decisions --status pending --thread-id <thread-id> --limit 50
```

`hub threads` enriches each thread with the linked `exec_state` from `JobStore`. `hub status` returns summary
counts across threads, decisions, approvals, external reviews, and active reservations.

## Early Read-Only Workbench Snapshot

Render a self-contained offline HTML snapshot for inspection without mutating hub or job state:

```bash
relaypass hub snapshot --format html --output workbench.html --state-dir <state-dir>
```

The snapshot joins both lifecycles and renders collaboration state, execution state, pending inbox cards, external
review findings, and bounded `changes.patch` excerpts. It is read-only: mutations stay in the CLI and MCP tools.

- `--format json` (default) returns the normalized snapshot envelope as JSON.
- `--format html --output <path>` writes offline HTML atomically and reports `output`, `bytes`, and `summary`.
- `--format html --raw` writes raw HTML directly for piping.
- `--limit` bounds collected records; `--max-diff-chars` bounds each job's patch excerpt.
- Linked patch files and output paths that traverse a symlink or junction fail closed or are skipped.

## End-to-End Web and Local Workflow

1. **Decision:** A local agent opens a thread linked to a job and pauses in `waiting_decision` with a structured
   decision ticket. A remote web client reads the inbox and submits the decision plus `must_preserve` invariants.
2. **Execution:** The local agent resumes with the recorded decision, runs the delegated job, and exposes job state
   and bounded diff evidence through the shared `--state-dir`.
3. **External review:** The remote reviewer records a verdict through the External Reviewer tools. Findings are split
   into blocking and advisory sets, and the job plus thread record the outcome.
4. **Blocking-only rework:** On `CHANGES_REQUESTED`, the local worker receives only blocking findings and invariant
   constraints, fixes them, and resubmits without refactoring unrelated code.
5. **Approval:** After a passing review, the action waits in `WAITING_APPROVAL` until a local human approves or
   rejects it with `relaypass approve <id>` or `relaypass reject <id>`. Thread, approval, and job records remain
   inspectable through `relaypass hub snapshot --format html --output workbench.html`.
