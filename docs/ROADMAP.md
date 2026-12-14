# relaypass Roadmap

This document tracks the planned architecture and release milestones beyond `v1.7.0`. Milestones represent design intent and sequencing rather than fixed release dates; scope may adjust as upstream engineering priorities evolve.

## Design Guardrails

Every planned feature must preserve relaypass's core invariants:

- **Zero runtime dependencies:** Python 3.11+ standard library only (`http.server`, `sqlite3`, `hmac`, `secrets`, `tomllib`, etc.).
- **Vendor and model neutrality:** No hardcoded model catalogs, no preferred cloud provider, and no client-specific lock-in. Remote web clients (such as ChatGPT Web or any Streamable HTTP MCP client) and local CLI/IDE agents (`agy`, `claude`, `codex`, `copilot`, `cursor`, `dsh`, `gemini`, `grok`, `kiro`, `opencode`, `qoder`) interact through the same vendor-neutral protocol.
- **Official interfaces only:** Use official local CLIs, official MCP specifications (`2025-03-26`), and official private/user-owned tunnels (such as OpenAI Secure MCP Tunnel or user-managed Cloudflare Named Tunnels). No browser DOM automation, no cookie extraction, and no credential proxying.
- **Fail-closed server-side gates:** Safety invariants (workspace boundaries, allow/deny globs, secret blocking, commit prohibition, worktree isolation, and approval gates) are always enforced mechanically by relaypass, never delegated to prompt instructions.

## Current Baseline (`v1.7.0`)

relaypass already provides the local execution, safety-gate, and stdio MCP foundation:

- 11 official local CLI adapters (including sandboxed headless `agy`, `claude`, `codex`, `opencode`, `qoder`, etc.) plus plugin entry points.
- Mechanical safety gates (`allow`/`deny` globs, `forbid_commit`, `--worktree` isolation, `--block-secrets`, `--max-files-changed`, `--max-diff-lines`, security-key `.git/config` drift checks, `--audit-log-unchanged`, and one-click `revert`).
- Composable rework and warm re-review loops (`extract_blocking_findings`, incremental fix diffs, anti-goalpost-shifting contracts, and 1-turn trailer clarification).
- Zero-dependency stdio MCP server (`relaypass mcp`) with 15 tools, resources, prompts, and `notifications/progress` streaming (see [MCP Server](MCP.md)).

### Gaps for Remote Web ↔ Local Agent Collaboration

Three concrete architectural gaps remain before a remote web MCP client (for example, ChatGPT Web acting as architect/reviewer) and local agents (for example, Antigravity `agy` or Codex acting as implementer/tester) can collaborate smoothly end to end:

1. **Remote MCP transport and caller isolation:** `relaypass mcp` is currently `stdio`-only and assumes a trusted local host, allowing arbitrary `cwd` and `verify_cmds`. Remote web callers require Streamable HTTP transport, constant-time Bearer authentication, and strict server-side workspace/capability locks.
2. **Remote HTTP call timeouts:** `relaypass_start` and `relaypass_cycle` currently block synchronously for the full duration of a worker/review cycle (often 2–10 minutes), which exceeds typical remote web MCP tool-call timeouts (30–120 seconds).
3. **Shared bidirectional collaboration hub:** relaypass is currently one-way (`Coordinator -> Worker`). Bidirectional collaboration needs a shared local state hub where remote web clients and local stdio/HTTP agents exchange threads, bounded context packets, architecture decision tickets, artifacts, and external review verdicts.

---

## Sequencing Note

Before starting **Phase 1 (`v1.8.0`)**, relaypass may ship small `v1.7.x` upstream reliability or efficiency improvements backported from real-world multi-agent usage. Once those upstream refinements settle, the remote MCP and collaboration-hub roadmap proceeds in three incremental milestones below.

---

## Phase 1 — `v1.8.0`: Remote MCP Transport, Caller Safety Locks & Async Dispatch

**Goal:** Let any MCP-capable remote web client safely inspect authorized local projects and delegate long-running gated jobs to local agents (`agy`, `codex`, `claude`, etc.) without exposing a full-privilege shell or hitting HTTP timeouts.

### Deliverables

1. **Zero-dependency Streamable HTTP MCP transport (`relaypass mcp --transport http`)**
   - Pure-stdlib `ThreadingHTTPServer` bound to `127.0.0.1` by default, implementing MCP `2025-03-26` Streamable HTTP (`POST /mcp`, optional SSE progress stream, session lifecycle).
   - Mandatory `Authorization: Bearer <token>` verified via `hmac.compare_digest` (auto-generated via `secrets.token_urlsafe(32)` when not supplied via env/config); explicit opt-in required to disable auth on private loopback-only tunnels.
2. **Remote Caller Policy Lock (fail-closed server-side boundary)**
   - `--allowed-roots <dir>` (repeatable): strictly restricts every `cwd`, `target_cwd`, and read tool to canonicalized paths inside authorized project roots (blocking symlinks and path traversal).
   - `--allowed-backends <list>`, `--require-worktree`, `--read-only`, and `--disable-verify-cmds` (or explicit verify-command allowlist) so prompt injection or hallucination from a remote web client cannot escape project boundaries or execute arbitrary commands.
3. **Non-blocking Async Delegation (timeout-proof over remote HTTP)**
   - `relaypass_dispatch` (or `async: true` on `relaypass_start` / `relaypass_cycle` / `relaypass_review` / `relaypass_flow_run`) launches a tracked background run in `JobStore` and returns `job_id` immediately.
   - `relaypass_poll` / `relaypass_wait` (`max_wait_seconds`, bounded e.g. `<= 25s`) returns incremental phase events, live status, gate details, and bounded diff/log summaries without tripping remote client timeouts.
4. **Bounded Read-Only Repo Context Tools & MCP Parity**
   - Add root-locked, secret-redacted, byte-capped read tools (`relaypass_repo_status`, `relaypass_repo_diff`, `relaypass_repo_read`) so web clients can read project context safely without a full-privilege filesystem/terminal MCP server.
   - Align existing MCP tool schemas in `relaypass/mcp_tools.py` with `v1.6.0`/`v1.7.0` CLI flags (`block_secrets`, `max_files_changed`, `max_diff_lines`, `resume_reviewer`) and expose `relaypass_stats` and `relaypass_validate`.
5. **Private Tunnel Integration Docs & Diagnostics**
   - Document standardized setup for **OpenAI Secure MCP Tunnel** (outbound-only private tunnel, recommended) and **Cloudflare Named Tunnel** (fallback with pinned versions, readiness probes, and Bearer auth).
   - Add optional `relaypass doctor` checks for remote MCP policy configuration.

---

## Phase 2 — `v1.9.0`: Shared Multi-Agent Collaboration Hub & External Reviewer Loop

**Goal:** Enable true bidirectional collaboration where a remote web client (architect/reviewer) and local CLI/IDE agents (implementers/testers) share one local-first task, decision, artifact, and review hub on the same `--state-dir`.

### Deliverables

1. **Local SQLite WAL Collaboration Store (stdlib `sqlite3`)**
   - Persist multi-agent collaboration threads, structured messages, artifact references, and advisory file reservations in a local SQLite WAL database under `--state-dir`, linked directly to existing `JobStore` `job_id` records.
   - Safe concurrent access between local stdio MCP sessions (e.g., Antigravity / Claude Code / Codex) and remote Streamable HTTP MCP sessions (e.g., ChatGPT Web).
2. **Explicit Collaboration State Machine & Mailbox Tools**
   - Lifecycle states: `OPEN` -> `NEEDS_CONTEXT` -> `PLANNING` -> `EXECUTING` -> `TESTING` -> `REVIEWING` -> `NEEDS_REVISION` -> `APPROVED` (plus `WAITING_DECISION`, `WAITING_APPROVAL`, `FAILED`, and `CANCELLED`).
   - Core MCP tools:
     - `relaypass_thread_create`, `relaypass_thread_list`, `relaypass_thread_get`
     - `relaypass_post_message`, `relaypass_inbox` (role-tagged, idempotency-keyed, bounded payloads)
     - `relaypass_request_decision` / `relaypass_submit_decision`: local agents pause cleanly with a structured decision ticket (`<50 KB` context packet + git diff) and resume once the architect records a decision and `must_preserve` invariants.
3. **First-Class External Reviewer Bridge**
   - `relaypass_submit_review` / `relaypass_request_revision` / `relaypass_approve`: lets a remote web client (or human/external agent) write a structured `PASS` / `CHANGES_REQUESTED` review directly into a `relaypass` job.
   - Reuses `v1.7.0` `extract_blocking_findings` and anti-goalpost-shifting rework contracts so local workers can automatically fix only blocking findings from an external web review.
4. **Human-in-the-Loop Local Approval Gate (`WAITING_APPROVAL`)**
   - High-risk mutations initiated by remote clients (`relaypass_apply`, `relaypass_revert`, non-worktree writes, or unapproved verify commands) pause in `WAITING_APPROVAL` until explicitly approved locally via `relaypass approve <id>` / `relaypass reject <id>` or `relaypass watch`.

---

## Phase 3 — `v2.0.0`: Local Workbench & Compliant Human-in-the-Loop Wake-Up

**Goal:** Make daily multi-agent web-plus-local workflows effortless to observe and steer while staying 100% compliant with platform terms and zero-dependency packaging.

### Deliverables

1. **Local-Only Read/Approve Workbench (`relaypass ui`)**
   - Lightweight pure-stdlib HTTP UI bound strictly to `127.0.0.1` (reusing relaypass's offline HTML audit report assets) to inspect active threads, pending `WAITING_DECISION` / `WAITING_APPROVAL` tickets, live phase progress, diffs, and cost/latency stats.
2. **Compliant Half-Automated Wake-Up Flow**
   - When a local agent enters `WAITING_DECISION` or `WAITING_APPROVAL`, optionally emit an OS desktop notification and a one-line handoff prompt (e.g., `Process pending relaypass ticket #t-...`).
   - Pasting that short prompt into the web client triggers one official user-initiated turn; the web client then pulls all context, diffs, and artifacts automatically through MCP and writes back its decision or review.

---

## Explicit Non-Goals (Out of `relaypass` Core)

To keep relaypass reliable, auditable, and compliant, the following remain permanently outside `relaypass` core:

- **Unattended web UI scraping or browser DOM injection:** Automating clicks/typing inside third-party web apps or scraping web cookies to emulate an inference API is fragile and may conflict with provider terms of service.
- **Third-party relay servers:** relaypass never hosts or routes user code, diffs, or credentials through an external SaaS backend.
- **Heavy desktop GUI frameworks:** Native desktop clients or optional browser notification badges belong in separate community projects consuming relaypass's local MCP or read-only status APIs.

---

## Prior Art & Protocol References

Architecture choices in this roadmap build on official specifications and lessons from open-source multi-agent MCP projects:

- **Protocol & Private Tunnels:** [Model Context Protocol Specification](https://modelcontextprotocol.io) (Streamable HTTP `2025-03-26`) and OpenAI's official Custom MCP Server / Secure MCP Tunnel documentation.
- **Multi-Agent MCP Coordination Patterns:** `Dicklesworthstone/mcp_agent_mail` and `Dicklesworthstone/mcp_agent_mail_rust` (persistent agent mailbox, thread state, and file reservations); `Fanch-hui/codex-bridge` (web-to-local multi-agent approvals and session control); `rullerzhou-afk/codex-chatgpt-bridge` (strict directional separation and private tunnel security boundary); `PyModel/antigravity-mcp` (live CLI inventory discovery).
