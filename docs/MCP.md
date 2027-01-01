# relaypass MCP server

`relaypass mcp` serves relaypass as a [Model Context Protocol](https://modelcontextprotocol.io) server over **stdio**
(default) or **Streamable HTTP (`2025-03-26`)** via `--transport http`.
It exposes the same gated job operations as the CLI — probe, doctor, start, reply, review, cycle, status, jobs,
apply, accept, revert, cancel, prune, report, stats, validate — plus declarative DAG execution, non-blocking async
dispatch/poll/wait, and bounded read-only repository context tools, and persisted jobs, flow checkpoints, and Markdown
audit reports as MCP resources, with no extra dependencies beyond the `relaypass` package.

For hardened remote HTTP transport, Bearer authentication, caller policy locks (`--require-approval`, `--allowed-root`), and private tunnel setup (OpenAI Secure MCP Tunnel / Cloudflare Named Tunnel), see [REMOTE_MCP.md](REMOTE_MCP.md). For multi-agent threads, decision tickets, external review loops, and local approvals, see [HUB.md](HUB.md).

The server is a plain JSON-RPC 2.0 loop: it never calls a vendor API directly, it only drives the official
headless CLIs already installed on the machine, and every job still passes through relaypass mechanical gates.

## Install

```bash
pip install relaypass
```

Or run it without a persistent install:

```bash
uvx relaypass mcp
```

The server is started by an MCP client, not by hand, so the command above normally appears only inside a client
configuration file.

## Register the server

Every stdio MCP client needs the same two things: the executable to launch and its arguments. relaypass uses the
`relaypass` console script with the `mcp` subcommand, and `--state-dir` points at the directory that holds job
state, artifacts, patches, and worktrees.

| Setting | Value |
| --- | --- |
| `command` | `relaypass` |
| `args` | `["mcp", "--state-dir", "<path-to-state-dir>"]` |

`<path-to-state-dir>` is a placeholder: replace it with a directory you own, for example a dedicated folder inside
your project or your per-user relaypass state directory. When `--state-dir` is omitted, relaypass falls back to the
`RELAYPASS_STATE_DIR` environment variable, then to the checkout `state/` directory in a source checkout, then to the
per-user relaypass configuration state directory.

Ready-to-copy files live in [`examples/mcp/`](../examples/mcp):

- `examples/mcp/claude_desktop_config.json`
- `examples/mcp/cursor_mcp.json`
- `examples/mcp/generic_stdio.md`

### Claude Desktop

Add the server to the Claude Desktop configuration file (`claude_desktop_config.json`), then restart the client:

```json
{
  "mcpServers": {
    "relaypass": {
      "command": "relaypass",
      "args": ["mcp", "--state-dir", "<path-to-state-dir>"]
    }
  }
}
```

### Cursor

Cursor reads the same `mcpServers` shape from a project `.cursor/mcp.json` or from its global MCP configuration:

```json
{
  "mcpServers": {
    "relaypass": {
      "command": "relaypass",
      "args": ["mcp", "--state-dir", "<path-to-state-dir>"]
    }
  }
}
```

### Any other stdio MCP client

Any client that can launch a subprocess and speak JSON-RPC over its stdin/stdout works. Pass the command and the
argument list above, send an `initialize` request first, and keep the process alive for the session. See
[`examples/mcp/generic_stdio.md`](../examples/mcp/generic_stdio.md) for a minimal session transcript.

`relaypass mcp` also accepts the shared store flags `--max-concurrent`, `--config`, and `--profile` when you need a
non-default slot budget or a named configuration profile, plus `--tool-profile {full,hub-review}` to narrow the exposed
tool surface (enforced fail-closed on both `tools/list` and `tools/call`):

- `full` (default): exposes all 40 tools.
- `hub-review`: exposes only the 16 collaboration and read-only repository inspection tools (`relaypass_repo_*`,
  `relaypass_thread_*`, `relaypass_post_message`, `relaypass_inbox`, `relaypass_artifact_*`, `relaypass_decisions`,
  `relaypass_submit_decision`, `relaypass_submit_review`, and `relaypass_request_revision`), blocking all local
  execution and workspace mutation tools (`start`, `cycle`, `dispatch`, `apply`, `revert`, `prune`, `flow_run`, etc.).

## Protocol surface

| Method | Behavior |
| --- | --- |
| `initialize` | Negotiates `protocolVersion`; supported versions are `2025-03-26` and `2024-11-05`, and an unknown version falls back to the latest supported one. Returns `capabilities.tools.listChanged = false`, `capabilities.resources = {"listChanged": false, "subscribe": false}`, `capabilities.prompts.listChanged = false`, `serverInfo` with the server name and relaypass version, and vendor-neutral `instructions` summarizing review writeback and read-back verification rules. |
| `ping` | Returns an empty result. |
| `tools/list` | Returns the active tool definitions (all 40 under `--tool-profile full`, or the 16 collaboration/read-only tools under `--tool-profile hub-review`) with their JSON Schema `inputSchema` and standard MCP `2025-03-26` `annotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`). |
| `tools/call` | Validates arguments, dispatches the tool, and returns an MCP tool result. A valid `params._meta.progressToken` opts into real-time `notifications/progress` messages. |
| `resources/list` | Lists up to 50 recent persisted jobs as `relaypass://job/<job_id>` and up to 25 recent flow checkpoints as `relaypass://flow/<flow_id>` resources (`application/json`). |
| `resources/templates/list` | Advertises the `relaypass://job/{job_id}`, `relaypass://job/{job_id}/report`, and `relaypass://flow/{flow_id}` URI templates. |
| `resources/read` | Reads `relaypass://job/<job_id>` (`application/json`), `relaypass://job/<job_id>/report` (`text/markdown`), or `relaypass://flow/<flow_id>` (`application/json`). |
| `prompts/list` | Lists the three built-in, vendor-neutral workflow prompts and their argument schemas. |
| `prompts/get` | Validates the prompt name and string arguments, then returns a rendered user message. |

Notifications (requests without an `id`) are accepted and answered with nothing, as JSON-RPC requires. For `tools/call`,
a non-empty string or integer `_meta.progressToken` enables `notifications/progress` in the same stdio framing as the
request. The server streams progress `0` when the tool starts, monotonic intermediate progress ticks (`1..95`) across
lifecycle phases for `relaypass_start`, `relaypass_reply`, `relaypass_review`, `relaypass_cycle`, and
`relaypass_flow_run` (`worker_started`, `gate_checked`, `verify_started`, `verify_completed`, `review_started`,
`review_completed`, `fix_round_started`, `completed`, and flow step milestones), and progress `100` with a completion
or failure message before the final response; requests without a valid token emit no progress notifications.

## Framing

The server accepts both stdio framings and always answers in the framing the request arrived in:

- **NDJSON** (default): one compact JSON object per line, terminated by `\n`.
- **Content-Length**: a `Content-Length: <n>` header block (case-insensitive, terminated by a blank line) followed by
  exactly `<n>` bytes of UTF-8 JSON.

A body shorter than its declared length, or an unreadable header, is answered with a JSON-RPC parse error in the same
framing; the transport loop keeps running.

## Tools

`tools/list` returns these 40 tools. Arguments marked **required** must be supplied; every other argument is optional
and falls back to the listed default. Model overrides are passed straight through to the backend CLI, so use whatever
model identifier that CLI accepts (written as `<model>` below).

| Tool | Required args | Optional args | What it does |
| --- | --- | --- | --- |
| `relaypass_probe` | – | `backends`, `use_cache` (default `true`) | Inspect which official relaypass CLI backends are installed and report availability, versions, and models. |
| `relaypass_doctor` | – | `cwd`, `backends`, `use_cache` (default `true`) | Run one-shot runtime, Git, state-directory, and backend diagnostics. |
| `relaypass_start` | `cwd`, `brief`, `backend` | `role` (`worker`/`readonly`, default `worker`), `model` (`<model>`), `effort`, `job_id`, `allow`, `deny`, `verify_cmds`, `enforce_verify` (default `false`), `worktree` (default `false`), `worktree_mode` (`never`/`auto`/`always`), `protect_default_branch` (default `false`), `max_files_changed`, `max_diff_lines`, `block_secrets` (default `false`), `allow_commit` (default `false`), `allow_non_git` (default `false`), `timeout` (default `900`, minimum `1`) | Start one gated relaypass job (a single backend turn protected by mechanical safety gates). |
| `relaypass_reply` | `job_id`, `message` | `timeout` (default `900`, minimum `1`) | Resume an existing job in its native backend session with a coordinator message. |
| `relaypass_review` | `job_id`, `backend` | `model` (`<model>`), `effort`, `verify_cmds`, `resume_reviewer`, `timeout` (default `900`, minimum `1`) | Run an independent zero-context read-only review of an existing job. |
| `relaypass_cycle` | `cwd`, `brief`, `backend` | `model` (`<model>`), `effort`, `reviewer_backend`, `reviewer_model` (`<model>`), `reviewer_effort`, `job_id`, `review` (default `true`), `allow`, `deny`, `verify_cmds`, `enforce_verify` (default `false`), `worktree` (default `false`), `worktree_mode` (`never`/`auto`/`always`), `protect_default_branch` (default `false`), `max_files_changed`, `max_diff_lines`, `block_secrets` (default `false`), `resume_reviewer`, `max_fix_rounds` (default `1`, minimum `0`), `max_credits`, `max_cost_usd`, `timeout` (default `900`, minimum `1`) | Run a full gated cycle: worker, verification, optional independent review, and bounded rework rounds. |
| `relaypass_status` | `job_id` | – | Inspect one persisted job, including its recorded rounds. |
| `relaypass_flow_run` | `spec_path`, `cwd` | `flow_id`, `resume_from`, `dry_run` (default `false`), `max_workers` (default `4`, minimum `1`) | Validate and execute a declarative TOML workflow DAG; dry runs return execution layers and Mermaid without backend calls. |
| `relaypass_jobs` | – | `limit` (default `20`, minimum `1`) | List active slots and the most recently updated jobs. |
| `relaypass_apply` | – | `job_id`, `job_ids`, `check_overlaps` (default `false`), `check` (default `false`), `three_way` (default `true`), `target_cwd`, `accept` (default `false`) | Safely check or apply a job patch: overlap check, dry-run check, three-way apply, optional accept. |
| `relaypass_accept` | `job_id` | `note`, `keep_worktree` (default `false`) | Accept a finished job and optionally remove its isolated worktree. |
| `relaypass_revert` | `job_id` | `reason` | Safely revert every file a job touched. |
| `relaypass_cancel` | `job_id` | `reason`, `keep_worktree` (default `false`) | Cancel a job and optionally keep its isolated worktree. |
| `relaypass_prune` | – | `keep_last`, `older_than_days`, `dry_run` (default `false`) | Clean up old terminal job directories that are provably idle. |
| `relaypass_report` | `job_id` | `format` (`markdown`/`html`, default `markdown`), `include_patch` (default `true`), `max_patch_bytes` (default `200000`, minimum `1`) | Render a persisted job as an inline Markdown or offline single-file HTML5 audit report. |
| `relaypass_dispatch` | `tool`, `arguments` | `idempotency_key` | Launch a long-running tool (`relaypass_start`/`reply`/`review`/`cycle`/`flow_run`) asynchronously and return `task_id`/`job_id` immediately (with optional disk-persisted deduplication). |
| `relaypass_poll` | `task_id` | `cursor` (default `0`), `max_events` (default `50`), `max_diff_chars` (default `8000`) | Fetch incremental phase events, live status, `elapsed_ms`, gate details, and bounded diff summary for a task or job. |
| `relaypass_wait` | `task_id` | `cursor` (default `0`), `max_wait_seconds` (default `20`, max `25`), `max_events` (default `50`), `max_diff_chars` (default `8000`) | Bounded wait (`<= 25s`) for new incremental events or task completion without tripping remote HTTP timeouts. |
| `relaypass_repo_status` | `cwd` | `max_entries` (default `200`, max `1000`) | Read bounded git branch, HEAD, and working-tree status for an authorized repository. |
| `relaypass_repo_diff` | `cwd` | `paths`, `staged` (default `false`), `base_ref`, `head_ref`, `max_bytes` (default `32000`, max `256000`), `redact` (default `true`) | Read a root-confined, secret-redacted, byte-capped git diff (working tree, staged, or strict commit-to-commit range via `base_ref` + `head_ref`). |
| `relaypass_repo_read` | `cwd`, `path` | `start_line` (default `1`), `end_line`, `max_bytes` (default `32000`, max `256000`), `redact` (default `true`) | Read a root-confined, secret-redacted, byte-capped line slice of one UTF-8 text file. |
| `relaypass_stats` | – | `days`, `backend` | Summarize local job latency, gate pass/rework rates, and spend telemetry from the JobStore. |
| `relaypass_validate` | `path` | `target` (`auto`/`config`/`flow`/`job`, default `auto`), `strict` (default `false`) | Validate a config, flow, or job file against schema and semantic rules. |
| `relaypass_thread_create` | `title` | `goal`, `cwd`, `job_id`, `created_by`, `state`, `must_preserve`, `thread_id` | Create a persistent multi-agent collaboration thread in the local SQLite WAL hub. |
| `relaypass_artifact_put` | `thread_id`, `name`, `content` | `encoding`, `kind`, `mime_type`, `summary`, `created_by`, `metadata`, `expected_sha256`, `idempotency_key`, `part_index`, `total_parts` | Store a verified deliverable. See [multipart uploads](HUB.md#verified-artifacts). |
| `relaypass_artifact_get` | `artifact_id` | `offset`, `max_chars` | Read up to 100,000 characters after full integrity verification. |
| `relaypass_artifact_list` | `thread_id` | `offset`, `limit` | List published metadata, newest first. |
| `relaypass_thread_update` | `thread_id` | `state`, `archived`, `title`, `goal`, `actor` | Edit properties or archive a thread without discarding history. |
| `relaypass_thread_list` | – | `state`, `job_id`, `cwd`, `query`, `include_archived`, `limit` (default `50`, max `200`) | List collaboration threads filtered by collaboration state, linked job, or working directory. |
| `relaypass_thread_get` | `thread_id` | `include_details` (default `true`) | Inspect a collaboration thread alongside its linked `JobStore` execution state, count fields, `decision_summary`, and decision/review details. |
| `relaypass_post_message` | `thread_id`, `sender`, `body` | `role`, `kind`, `recipient`, `artifact_refs`, `idempotency_key` | Post a bounded, role-tagged, idempotent message to a collaboration thread. |
| `relaypass_inbox` | – | `thread_id`, `recipient`, `role`, `cursor` (default `0`), `limit` (default `50`, max `200`) | Poll cursor-paginated agent mailbox messages across a thread or the entire hub. |
| `relaypass_request_decision` | `thread_id`, `question` | `requested_by`, `options`, `context_packet`, `diff_excerpt`, `job_id`, `cwd`, `auto_context` (default `true`), `decision_id`, `supersede_decision_ids`, `review_target`, `scope_paths` | Pause a thread in `waiting_decision` with a bounded, secret-redacted decision ticket, optional pinned `review_target`/`scope_paths`, optional atomic cancellation of superseded same-thread tickets, and `handoff_prompt` / `review_prompt` wake-up prompts. |
| `relaypass_submit_decision` | `decision_id`, `decision` | `decided_by`, `rationale`, `must_preserve`, `next_state`, `message_body`, `message_sender`, `message_role`, `message_kind`, `artifact_refs`, `idempotency_key`, `cancel_decision_ids`, `expected_head`, `review_target`, `scope_paths`, `cwd` | Atomically resolve a pending decision ticket (optionally posting a review message, verifying `expected_head` or fail-closed path-scoped `review_target`/`scope_paths`, cancelling obsolete same-thread pending tickets, and propagating `must_preserve` invariants) with idempotency and read-back verification (`verified_head`, `verified_review_target`, `head_verification_mode`, `verified_scope_paths`). |
| `relaypass_decisions` | – | `decision_id`, `thread_id`, `status` (`pending`/`resolved`/`cancelled`), `limit` (default `50`, max `200`) | Inspect one decision ticket or list decision tickets filtered by thread or status. |
| `relaypass_submit_review` | `job_id`, `verdict` | `reviewer`, `summary`, `findings`, `body`, `thread_id`, `must_preserve`, `review_id` | Record an authoritative external review (`PASS` / `CHANGES_REQUESTED`) into SQLite and `JobStore` with fail-closed contradictory-PASS checks. |
| `relaypass_request_revision` | `job_id` | `reviewer`, `summary`, `findings`, `body`, `thread_id`, `must_preserve`, `review_id` | Request blocking-only rework on a job and return a ready-to-use `rework_prompt` excluding `P3`/`LOW` advisories. |
| `relaypass_approve` | – | `job_id`, `thread_id`, `reviewer`, `summary`, `must_preserve`, `request_local_approval` (default `false`) | Approve a job or thread directly, or queue a local `waiting_approval` ticket for human confirmation. |
| `relaypass_approvals` | – | `approval_id`, `thread_id`, `job_id`, `status`, `limit` (default `50`, max `200`) | Inspect one local approval ticket or list approval tickets by status/thread/job. |
| `relaypass_reserve_files` | – | `thread_id`, `agent`, `paths`, `reason`, `ttl_seconds` (default `1800`), `release_reservation_id` | Record or release advisory file reservations and detect overlapping active reservations across agents. |

A successful `tools/call` returns `isError: false`, a single `content` item whose `text` is the compact JSON payload,
and the same payload again in `structuredContent`.

## Prompts

`prompts/list` advertises these built-in prompts; `prompts/get` accepts `name` plus an optional `arguments` object and
returns a rendered user message. Argument values must be strings, unknown arguments are rejected, and required arguments
must be present.

| Prompt | Required arguments | Optional arguments | Workflow |
| --- | --- | --- | --- |
| `delegate-with-gates` | `cwd`, `backend`, `task` | `allow`, `verify_cmd` | Delegate implementation with mechanical gates, verification, and explicit acceptance checks. |
| `independent-code-review` | `job_id`, `reviewer_backend` | – | Request a zero-context, read-only review using the persisted job and audit report. |
| `parallel-worktree-compare` | `cwd`, `task` | `backends` | Compare isolated worktree implementations, inspect overlaps, and review reports before applying changes. |

## Error model

| Situation | Response |
| --- | --- |
| Unknown tool name | JSON-RPC error `-32602` (Invalid params) whose `error.data` is the structured relaypass error (`code: "unknown_tool"`, `message`, `details`). Call `tools/list` for the available tools. |
| Any other relaypass failure (unknown or mistyped argument, missing required argument, gate failure, backend error) | A successful JSON-RPC response whose MCP result has `isError: true`; `content[0].text` is `{"error": {"code", "message", "details"}}` and there is no `structuredContent`. |
| Malformed JSON | JSON-RPC error `-32700` (Parse error). |
| Not a JSON-RPC 2.0 request | JSON-RPC error `-32600` (Invalid request). |
| Unknown method | JSON-RPC error `-32601` (Method not found). |
| Unexpected exception inside a tool | JSON-RPC error `-32603` (Internal error); the transport loop stays alive. |

Argument validation is fail-closed: an unknown argument, a wrong JSON type, a value outside an `enum`, a value below a
`minimum`, or a missing required argument is rejected before any backend turn starts.

## Safety notes

- **Gates stay server-side.** `allow`/`deny` globs, verification commands, commit prohibition, worktree isolation, and
  the read-only role are enforced mechanically by relaypass after every backend turn, no matter what the caller asks for.
- **Official CLIs only.** relaypass drives the official headless CLIs found on `PATH` through its built-in adapter
  registry (plus any `relaypass.adapters` entry-point plugin you deliberately install). It never talks to a vendor API
  directly and never proxies credentials.
- **stdout is reserved for JSON-RPC.** Tool execution runs with stdout redirected to stderr and runner calls run quiet,
  so a chatty backend cannot corrupt the transport stream. Point the client's stderr at a log if you want progress.
- **State directory is the blast radius.** Job records, prompts, patches, and worktrees live under `--state-dir`; use a
  dedicated directory, and prefer `worktree: true` for jobs that write files.

## Resources

`resources/list` returns up to 50 recent persisted jobs (`relaypass://job/<job_id>`) and up to 25 recent flow checkpoints (`relaypass://flow/<flow_id>`), all with MIME type `application/json`. `resources/templates/list` advertises all three supported URI patterns so clients can construct resource requests for arbitrary valid IDs. `resources/read` serves:

- `relaypass://job/<job_id>` — persisted `job.json` (`application/json`)
- `relaypass://job/<job_id>/report` — standalone Markdown audit report (`text/markdown`)
- `relaypass://flow/<flow_id>` — persisted flow checkpoint JSON with a `resume_hint` (`application/json`)

Resource URIs validate IDs strictly against `JOB_ID_RE`; invalid URIs, traversal attempts, missing jobs or flows, corrupt files, and unsafe checkpoint paths return JSON-RPC error `-32602`.
