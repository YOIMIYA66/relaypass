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

The Collaboration Hub and External Reviewer MCP surface exposes seventeen tools. Local clients reach them over stdio;
remote clients reach the same tools through the Streamable HTTP MCP transport on the same `--state-dir`.

| Tool | Purpose |
| :--- | :--- |
| `relaypass_thread_create` | Create a collaboration thread with goal, optional `job_id`, and `must_preserve` invariants. |
| `relaypass_thread_list` | Search title, goal, ID, cwd and messages. Combine with state, job or cwd filters. |
| `relaypass_thread_update` | Change title, goal, state or archive visibility. |
| `relaypass_artifact_put` | Upload a file, patch, report or bundle. |
| `relaypass_artifact_list` | Page through published metadata. |
| `relaypass_artifact_get` | Verify and read an artifact by ID. |
| `relaypass_thread_get` | Fetch one thread with message, pending decision, pending approval, and reservation counts plus `decision_summary` and decision/review details. |
| `relaypass_post_message` | Append a structured thread message (role, kind, recipient, artifact refs, optional idempotency key). |
| `relaypass_inbox` | Page through thread or global messages using a monotonic cursor. |
| `relaypass_request_decision` | Pause a thread in `waiting_decision` with a bounded context packet, diff excerpt, options, optional pinned `review_target`/`scope_paths`, optional `supersede_decision_ids`, and `handoff_prompt` / `review_prompt` wake-up prompts. |
| `relaypass_submit_decision` | Atomically resolve a pending decision ticket with optional review message (`message_body`), `idempotency_key`, `expected_head` or path-scoped `review_target`/`scope_paths` verification, `cancel_decision_ids`, and `must_preserve` updates. |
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
relaypass hub decision-cancel <decision-id> --by local_user --reason "superseded" --state-dir <state-dir>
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

## Verified artifacts

Use a private state directory shared only among trusted participants. Hub readers can read the
original bytes, even with a read-only MCP policy. Repository root filters do not isolate Hub data.
Remove secrets before uploading. Treat all downloads as untrusted input and inspect patches before applying.

Call `relaypass_artifact_put` with a thread ID, a display name such as `src/example.py`, and
`content`. Use UTF-8 text (default) or set `encoding` to `base64` for binary data. Send at most
512 KiB of decoded bytes per call and 2 MiB in total. For an exact copy, provide the hex
`expected_sha256` of the complete original bytes. Labels are never used as filesystem paths.

For multipart uploads, choose one unique printable ASCII `idempotency_key` without spaces
and repeat all metadata including the digest and `total_parts` (2–1024) on each call.
Start with `part_index` 0, then follow `next_part_index`. Split text on character boundaries
or encode each binary chunk separately. Retrying the same part is safe. Changed input under
an existing key is rejected. Unfinished uploads remain in the private Hub database. The final
response has `complete: true`, an `artifact_id` and the SHA-256. Use the ID in a message's
`artifact_refs` to point reviewers to the deliverable.

List metadata with `relaypass_artifact_list` (default 100 rows, maximum 200, zero-based offset).
Read with `relaypass_artifact_get` and follow `next_offset` while `truncated` is true.
Offsets count characters in the returned encoding. Concatenate pages before decoding base64.
Each page verifies the complete blob. The local CLI previews the first 40,000 characters by
default. An explicit `--out` writes the full verified bytes and replaces an existing regular file.

```sh
relaypass hub artifacts <thread-id>
relaypass hub artifact-get <artifact-id> --out review.patch
git apply --check review.patch
relaypass hub threads --query "release" --cwd . --include-archived
relaypass hub thread-close <thread-id>
relaypass hub thread-close <thread-id> --archive
relaypass hub thread-archive <thread-id>
relaypass hub thread-archive <thread-id> --unarchive
relaypass hub thread-prune --older-than-days 7 --dry-run
relaypass hub thread-prune --older-than-days 7 --cwd . --keep-state
```

Closing changes state. Archiving hides the thread from default listings independently of state. Use `thread-close --archive` to close and archive in one step, or `thread-prune --older-than-days N` (with `--dry-run` to preview and optional `--keep-state` to preserve current state) to soft-archive stale threads. Pruning automatically skips threads in `waiting_decision` or `waiting_approval`, threads with pending decisions or approvals, threads linked to an active job slot, and malformed timestamps. To resume a closed and archived thread, call `relaypass_thread_update` with `state` set to
`open` and `archived` set to false. Neither action deletes messages or artifacts. Back up
the Hub database and the adjacent `hub_artifacts` directory together before upgrading.
