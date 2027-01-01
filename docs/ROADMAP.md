# relaypass Roadmap

relaypass — A local-first control plane for coding agents.

Delegate work across coding CLIs, coordinate decisions, verify changes, and approve results with evidence.

This document tracks the architecture and release milestones beyond `v1.7.1`. **All three core roadmap phases (`v1.8.0`–`v2.0.0`) plus the `v2.1.0`–`v2.4.6` follow-up releases have shipped on `main`.** Future milestone scope below represents candidate priorities informed by real usage rather than fixed release dates.

## Design Guardrails

Every planned feature must preserve relaypass's core invariants:

- **Zero runtime dependencies:** zero third-party runtime dependencies (`dependencies = []`, Python 3.11+ standard library only — `http.server`, `sqlite3`, `hmac`, `secrets`, `tomllib`, etc.). Dev/test/build-time tooling (linters, type checkers, test harnesses, or offline UI asset verification) is welcome so long as the shipped wheel stays zero-dependency and fully offline.
- **Vendor and model neutrality:** No hardcoded model catalogs, no preferred cloud provider, and no client-specific lock-in. Remote web clients (such as ChatGPT Web or any Streamable HTTP MCP client) and local CLI/IDE agents (`agy`, `claude`, `codex`, `copilot`, `cursor`, `dsh`, `gemini`, `grok`, `kiro`, `opencode`, `qoder`) interact through the same vendor-neutral protocol.
- **Official interfaces only:** Use official local CLIs, official MCP specifications (`2025-03-26`), and official private/user-owned tunnels (such as OpenAI Secure MCP Tunnel or user-managed Cloudflare Named Tunnels). No browser DOM automation, no cookie extraction, and no credential proxying.
- **Fail-closed server-side gates:** Safety invariants (workspace boundaries, allow/deny globs, secret blocking, commit prohibition, worktree isolation, and approval gates) are always enforced mechanically by relaypass, never delegated to prompt instructions.
- **Focused adapter scope:** Keep the official built-in CLI adapter roster frozen at the current 11 adapters unless a major ecosystem gap arises. Prioritize collaboration reliability, task recovery, rework efficiency, and approval UX over adding more adapters.

## Historical Baseline (`v1.7.1`)

At this milestone, relaypass provided the local execution, safety-gate, and stdio MCP foundation:

- 11 official local CLI adapters (including sandboxed headless `agy`, `claude`, `codex`, `opencode`, `qoder`, etc.) plus plugin entry points.
- Mechanical safety gates (`allow`/`deny` globs, `forbid_commit`, `--worktree` / smart `worktree_mode` and default-branch protection, `--block-secrets`, `--max-files-changed`, `--max-diff-lines`, security-key `.git/config` drift checks, `--audit-log-unchanged`, and one-click `revert`).
- Composable rework and warm re-review loops (`extract_blocking_findings`, incremental fix diffs, anti-goalpost-shifting contracts, streaming `max_turns` brake, and 1-turn trailer clarification).
- Zero-dependency stdio MCP server (`relaypass mcp`) with 15 tools, resources, prompts, and `notifications/progress` streaming (see [MCP Server](MCP.md)).

### Gaps for Remote Web ↔ Local Agent Collaboration

Three gaps motivated the subsequent `v1.8` and `v1.9` milestones before a remote web MCP client (for example, ChatGPT Web acting as architect/reviewer) and local agents (for example, Antigravity `agy` or Codex acting as implementer/tester) can collaborate smoothly end to end:

1. **Remote MCP transport and caller isolation:** `relaypass mcp` was `stdio`-only and assumes a trusted local host, allowing arbitrary `cwd` and `verify_cmds`. Remote web callers require Streamable HTTP transport, constant-time Bearer authentication, and strict server-side workspace/capability locks.
2. **Remote HTTP call timeouts:** `relaypass_start` and `relaypass_cycle` originally blocked synchronously for the full duration of a worker/review cycle (often 2–10 minutes), which exceeds typical remote web MCP tool-call timeouts (30–120 seconds).
3. **Shared bidirectional collaboration hub:** The workflow was initially one-way (`Coordinator -> Worker`). Bidirectional collaboration needs a shared local state hub where remote web clients and local stdio/HTTP agents exchange threads, bounded context packets, architecture decision tickets, artifacts, and external review verdicts.

---

## Sequencing Note

With `v1.7.1` and follow-up worktree/default-branch protection refinements landed on `main`, the remote MCP, shared collaboration hub, and local workbench roadmap proceeds in three incremental milestones below.

---

## Phase 1 — `v1.8.0` (Shipped): Remote MCP Transport, Caller Safety Locks & Async Dispatch

**Goal:** Let any MCP-capable remote web client safely inspect authorized local projects and delegate long-running gated jobs to local agents (`agy`, `codex`, `claude`, etc.) without exposing a full-privilege shell or hitting HTTP timeouts.

### Deliverables

1. **Zero-dependency Streamable HTTP MCP transport (`relaypass mcp --transport http`)**
   - Pure-stdlib `ThreadingHTTPServer` bound to `127.0.0.1` by default, implementing MCP `2025-03-26` Streamable HTTP (`POST /mcp`, optional SSE progress stream, session lifecycle).
   - Mandatory `Authorization: Bearer <token>` verified via `hmac.compare_digest` (auto-generated via `secrets.token_urlsafe(32)` when not supplied via env/config); explicit opt-in required to disable auth on private loopback-only tunnels.
2. **Remote Caller Policy Lock (fail-closed server-side boundary)**
   - `--allowed-roots <dir>` (repeatable): strictly restricts every `cwd`, `target_cwd`, and read tool to canonicalized paths inside authorized project roots (blocking symlinks and path traversal).
   - `--allowed-backends <list>`, `--require-worktree`, `--read-only`, and `--disable-verify-cmds` (or explicit verify-command allowlist) so prompt injection or hallucination from a remote web client cannot escape project boundaries or execute arbitrary commands.
3. **Non-blocking Async Delegation (timeout-proof over remote HTTP)**
   - `relaypass_dispatch` launches a tracked background run in `JobStore` and returns `task_id`/`job_id` immediately, with optional disk-persisted `idempotency_key` deduplication (replays return the existing `task_id` with `deduplicated: true`; mismatched payloads fail closed with `idempotency_conflict`).
   - Explicit cancellation (`cancelled`) and dead-runner reconciliation (`aborted`/`cancelled`) semantics, plus restart-safe cursor-paginated events so long runs survive server restarts.
   - `relaypass_poll` / `relaypass_wait` (`max_wait_seconds`, bounded `<= 25s`) return incremental phase events, live status, `elapsed_ms`, gate details, and bounded diff/log summaries without tripping remote client timeouts — intentionally avoiding misleading heuristic ETAs for high-variance agent runs.
4. **Bounded Read-Only Repo Context Tools & MCP Parity**
   - Add root-locked, secret-redacted, byte-capped read tools (`relaypass_repo_status`, `relaypass_repo_diff`, `relaypass_repo_read`) so web clients can read project context safely without a full-privilege filesystem/terminal MCP server.
   - Align existing MCP tool schemas in `relaypass/mcp_tools.py` with `v1.6.0`/`v1.7.0` CLI flags (`block_secrets`, `max_files_changed`, `max_diff_lines`, `resume_reviewer`) and expose `relaypass_stats` and `relaypass_validate`.
5. **Private Tunnel Integration Docs & Diagnostics**
   - Document standardized setup for **OpenAI Secure MCP Tunnel** (outbound-only private tunnel, recommended) and **Cloudflare Named Tunnel** (fallback with pinned versions, readiness probes, and Bearer auth).
   - Add optional `relaypass doctor` checks for remote MCP policy configuration.

### Definition of Done (`v1.8.0`)

- A 30-minute local job can be tracked across multiple remote HTTP requests and server restarts via incremental cursors.
- Retried `relaypass_dispatch` calls with the same `idempotency_key` return the original task (`deduplicated: true`) without executing a second model run, while key reuse with different arguments fails closed (`idempotency_conflict`).
- Unauthorized paths and commands fail closed under the remote caller policy lock.

---

## Phase 2 — `v1.9.0` (Shipped): Shared Multi-Agent Collaboration Hub & External Reviewer Loop

**Goal:** Enable true bidirectional collaboration where a remote web client (architect/reviewer) and local CLI/IDE agents (implementers/testers) share one local-first task, decision, artifact, and review hub on the same `--state-dir`.

### State Model & Authority Matrix

Execution state and collaboration state are split explicitly so each layer has one clear owner:

- **Execution State (`JobStore`):** `queued`, `running`, `verifying`, `reviewing`, `fixing`, `completed`, `failed`, `cancelled` (plus `aborted` on dead-runner reconciliation).
- **Collaboration State (SQLite):** `open`, `planning`, `needs_context`, `waiting_decision`, `waiting_approval`, `needs_revision`, `approved`, `closed`.

An execution job can be `completed` while its collaboration thread remains in `waiting_approval` or `needs_revision`, so merging the two lifecycles into one state list would lose information and force brittle transitions.

To keep JSON records and SQLite from drifting, each class of data has exactly one source of truth:

| Data | Single Source of Truth |
| :--- | :--- |
| Job execution records | `JobStore` (`job.json`) |
| Raw execution logs | Filesystem (`jobs/<id>/...`) |
| Patches & diffs | Filesystem (`changes.patch`) |
| Collaboration threads, agent messages, decision tickets, external review records (linked by `job_id`) | Local SQLite WAL (`hub.db`) |

An early internal read-only workbench prototype will run during `v1.9.0` to validate the SQLite/`JobStore` schemas against real inspection ergonomics before `v2.0.0` GA.

### Deliverables

1. **Local SQLite WAL Collaboration Store (stdlib `sqlite3`)**
   - Persist multi-agent collaboration threads, structured messages, artifact references, and advisory file reservations in a local SQLite WAL database under `--state-dir`, linked directly to existing `JobStore` `job_id` records.
   - Safe concurrent access between local stdio MCP sessions (e.g., Antigravity / Claude Code / Codex) and remote Streamable HTTP MCP sessions (e.g., ChatGPT Web).
2. **Explicit Collaboration State Machine & Mailbox Tools**
   - Collaboration lifecycle states: `open`, `planning`, `needs_context`, `waiting_decision`, `waiting_approval`, `needs_revision`, `approved`, and `closed` (owned by SQLite; execution states stay in `JobStore`).
   - Core MCP tools:
     - `relaypass_thread_create`, `relaypass_thread_list`, `relaypass_thread_get`
     - `relaypass_post_message`, `relaypass_inbox` (role-tagged, idempotency-keyed, bounded payloads)
     - `relaypass_request_decision` / `relaypass_submit_decision`: local agents pause cleanly with a structured decision ticket (`<50 KB` context packet + git diff) and resume once the architect records a decision and `must_preserve` invariants.
3. **First-Class External Reviewer Bridge**
   - `relaypass_submit_review` / `relaypass_request_revision` / `relaypass_approve`: lets a remote web client (or human/external agent) write a structured `PASS` / `CHANGES_REQUESTED` review directly into a `relaypass` job.
   - Reuses `v1.7.0` `extract_blocking_findings` and anti-goalpost-shifting rework contracts so local workers can automatically fix only blocking findings from an external web review.
4. **Human-in-the-Loop Local Approval Gate (`WAITING_APPROVAL`)**
   - High-risk mutations initiated by remote clients (`relaypass_apply`, `relaypass_revert`, non-worktree writes, or unapproved verify commands) pause in `WAITING_APPROVAL` until explicitly approved locally via `relaypass approve <id>` / `relaypass reject <id>` or `relaypass watch`.

### Definition of Done (`v1.9.0`)

- Two distinct clients — e.g., a remote web MCP client and a local CLI/IDE agent — complete a full decision -> execution -> external review -> blocking-only rework -> approval loop over one shared `--state-dir`.

---

## Phase 3 — `v2.0.0` (Shipped): Gate-First Local Workbench & Compliant Human-in-the-Loop Wake-Up

**Goal:** Deliver a genuinely high-craft, host-neutral **Gate-First Control Plane & Evidence-Driven Approval Workbench** (`relaypass ui`) that makes daily multi-agent web-plus-local workflows effortless to inspect, decide, and approve—while keeping zero runtime dependencies and 100% platform-terms compliance.

Phase 1 (Inbox and Gate X-Ray) merged in PR #53 and Phase 2 (Lineage and Telemetry) completes the four views in `v2.0.0`. All four were exercised in a local browser. See the [Workbench guide](WORKBENCH.md).

### Positioning & Craft Principles

- **Differentiated by relaypass's core moat (not another chat wrapper or generic Kanban board):** Rather than duplicating terminal chat shells or general task launchers, `relaypass ui` focuses on what only relaypass enforces mechanically—safety-gate evidence, cross-agent blind-review rework lineage, and Web ⇄ Local decision/approval handoffs.
- **Zero runtime dependencies != barebones UI:** The backend uses pure Python stdlib (`http.server` + SSE) bound strictly to loopback (`127.0.0.1` by default, or `::1`); the frontend ships as self-contained offline assets packaged in the wheel using modern native CSS (custom properties, light/dark themes, container queries, precision typography), modular vanilla ES, crisp SVG visualizations, and keyboard-first navigation (`Cmd/Ctrl+K`, `J`/`K`, `A`/`R`)—zero runtime Node/npm/pip/CDN dependencies.
- **100% host-neutral delivery:** The primary surface is the standalone local web workbench (`relaypass ui`) with responsive wide and compact (`?mode=compact`) layouts that use the same local HTTP interface without host-specific glue in relaypass core.

### Deliverables

1. **Gate-First Approval Workbench (`relaypass ui`) — Four Differentiated Core Views**
   - **Gate X-Ray Diff Inspector (P0):** Split/unified diff view overlaid directly with mechanical gate evidence—per-file `allow_globs`/`deny_globs` ownership badges, out-of-scope violation locks, `--block-secrets` redacted finding highlights, `.git/config` security-key drift alerts, multi-worktree patch overlap warnings, and explicit confirmation for `Apply` / `Revert`.
   - **Web ⇄ Local Decision & Approval Inbox (P0):** Priority inbox pinning `WAITING_DECISION` (awaiting remote architect input) and `WAITING_APPROVAL` (awaiting local human authorization) tickets, showing bounded `<50 KB` context packets, key diff excerpts, one-click local `Approve` / `Reject`, and one-click short handoff prompt copy.
   - **Cycle & Rework Lineage (P1):** Structured timeline tracing each run from `Worker R1 -> Mechanical Gates -> Blind Review (Blocking vs. Advisory) -> Incremental Fix Diff -> Warm Re-review -> PASS`, surfacing blocking findings and anti-goalpost-shifting contracts without sifting through raw logs.
   - **Grounded Telemetry (P2):** Visual analytics backed directly by `relaypass stats`: gate-pass and rework rates, top recorded violations, and per-backend latency and cost aggregates. The first-pass rate is unavailable when the upstream data does not provide it.
2. **Compliant Half-Automated Wake-Up Flow**
   - When a local agent enters `WAITING_DECISION` or `WAITING_APPROVAL`, optionally emit an OS desktop notification and a one-line handoff prompt (e.g., `Process pending relaypass ticket #t-...`).
   - Pasting that short prompt into the web client triggers one official user-initiated turn; the web client then pulls all context, diffs, and artifacts automatically through MCP and writes back its decision or review.
3. **Decoupled Local Read/Approve API**
   - Expose a loopback JSON + SSE API independently of the wide and compact presentations. Embedded MCP Apps (`SEP-1865`, `ui://`) are not yet available; that is a separate follow-up.

### Definition of Done (`v2.0.0`)

- A user can inspect changed files, gate evidence, review findings, rework lineage, and approve or revert a run in the local workbench without reading raw JSON logs.

---

## Follow-Up Releases (`v2.1.0`–`v2.4.6`, Shipped)

- **`v2.1.0` (Shipped):** Native `relaypass tunnel` management (`init`, `supervise`, `status`, `restart`, `roots`, `add-root`, `remove-root`) with Windows DPAPI credential storage, `--allowed-roots-file`, `--notify` desktop alerts, and dynamic-root MCP startup, plus `v1.9.x` audit hardening.
- **`v2.2.0` (Shipped):** Immutable SHA-256 Hub artifacts (`relaypass_artifact_put/get/list`), thread lifecycle/search (`relaypass_thread_update`, `--query`, `--include-archived`), `relaypass tunnel doctor` & `--apply-restart`, authenticated Workbench Hub APIs, and the componentized bilingual (`中文 / EN`) **Frosted Acrylic Dock** WebUI under `web/` compiled offline into `relaypass/ui_assets/` with strict `style-src 'self'` CSP compliance (zero runtime dependencies, zero CDN assets).
- **`v2.3.0` & `v2.3.1` (Shipped):**
  - **Multi-role flow primitives & parity:** Parallel multi-reviewer cycles (`cycle.reviewers` with merged, deduplicated blocking findings), flow-level shared detached worktree (`flow.shared_worktree`, reused across resumes with parallel writers fail-closed), declarative `require_approval` / `approval_summary` pause points backed by `HubStore` (`waiting_approval`), agent content-gate/review options (`block_secrets`, `max_files_changed`, `max_diff_lines`, `resume_reviewer`), and `{{ worktree_path }}` prompt template variable.
  - **Workbench observability & lineage:** Evidence citation badges (`uncited` / `unverified` checked against loaded catalogs), top `AttentionStrip` (`decision > approval > failure > review > stuck`), `Promise.allSettled` polling with per-source `Stale` badges, tri-state `worker_alive` detection (`Worker Lost`) & task-grouped `ActiveWorkersStrip`, compact horizontal tabs (`?mode=compact`), short-viewport overflow containment, and `LineageDag` with parallel reviewer wave grouping (`review_group`).
  - **Thread lifecycle & lock hardening:** One-click atomic **close & archive** (`relaypass hub thread-close --archive`, `POST /api/threads/<id>/close-archive`), safe stale-thread batch soft-archive (`HubStore.prune_threads`, `relaypass hub thread-prune`, `POST /api/threads/prune` + live Workbench preview drawer), and `file_lock` process `born` timestamp verification preventing PID-reuse deadlocks (`v2.3.1`).
- **`v2.4.0`–`v2.4.6` (Shipped):**
  - **Gate X-Ray inline diff annotations & rework bridge:** Click diff line numbers in unified or split view to persist `P0`–`P3` inline annotations with optional behavior tags in SQLite `hub.db`, and submit open annotations directly as a `CHANGES_REQUESTED` external review + copyable blocking-only rework prompt (with sticky `100cqi` zero-clipping layout and accurate context line numbering).
  - **Privacy-sanitized failure-case export (`relaypass eval export`):** Read-only, zero-dependency TraceDance-style JSONL/JSON exporter capturing mechanical gate blocks, verify failures, blocking review findings, and human Gate X-Ray inline annotations with mandatory credential and local path/username scrubbing.
  - **Flow profile reuse (`flow.toml`):** Reference `[profiles.<name>]` directly inside `[agents.<name>]` with fail-closed `deny`/`audit_logs` union semantics and synced `flow-spec.schema.json`.
  - **Cross-platform tunnel supervision templates:** Pure-stdlib `relaypass tunnel service-template` generating validated macOS `launchd` `.plist` and Linux `systemd --user` `.service` templates without embedding secrets.
  - **Remote MCP tool profiles & doctor refresh hints (`v2.4.1`):** Optional `--tool-profile {full,hub-review}` on `relaypass mcp` and `relaypass tunnel init` (fail-closed across `tools/list` and `tools/call`) plus `relaypass tunnel doctor` `mcp_tools` drift detection reminding operators to refresh cached remote connectors after upgrades or profile switches.
  - **Pre-freeze security, gate, lock & resilience hardening (`v2.4.2`–`v2.4.3`):** Hardened multiline/inline/multi-word-path export redaction, single-parse resolved remote `flow_run` caller policy & flow checkpoint root isolation, mechanical gate re-verification on `apply`/`accept`, unified DAG halt states, unborn-repo & unscanned-file content gates, live-lock unknown-born protection, per-entry fail-closed `active.json` & locked thread pruning, idempotent Hub/Job review dual-writes (`must_preserve`-checked & default-retry reconciled) & cross-job thread-binding checks, atomic staged `tunnel init` (with strict diagnostic-snapshot separation), and `service-template` absolute/escaped unquoted systemd `EnvironmentFile=` rendering.
  - **Atomic decision writeback, path-scoped verification, Workbench review prompts & `ToolAnnotations` (`v2.4.4`–`v2.4.6`):** Single-transaction `relaypass_submit_decision` writeback (atomic thread message, `idempotency_key` strict replay/conflict protection, write-lock `expected_head` and fail-closed path-scoped `review_target`/`scope_paths` verification across unrelated forward commits + inherited `cwd`/`job_id` `allowed_roots` enforcement, and `cancel_decision_ids`), `relaypass hub decision-cancel` & `supersede_decision_ids`, `build_decision_review_prompt` (`review_prompt`) + Workbench snapshot `Copy writeback` dual button, full-thread `thread_get.decision_summary`, MCP `initialize` `SERVER_INSTRUCTIONS`, commit-verified dual-ref `relaypass_repo_diff(..., head_ref=...)`, and explicit fail-closed MCP `2025-03-26` `ToolAnnotations` + workflow-guided descriptions + refresh-aware `tools_hash` across all 40 tools without expanding tool counts (`hub-review=16`, `full=40`).

## Planned — `v2.5.0` Candidates: Mechanical Failure Replay & Embedded Surfaces

Candidate items informed by real usage after `v2.4.0`:

### P1 — Regression & Evaluation Loop
- **Mechanical failure-case replay (`relaypass eval replay`):** Replay exported `relaypass.failure_case.v1` cases against candidate models/prompts through deterministic mechanical gates first (zero extra judge cost), with optional opt-in adapter-backed rubric checks for semantic tags once sufficient local cases accumulate.

### P2 — Embedded Surfaces
- **Embedded MCP Apps (`SEP-1865`, `ui://`):** Continue tracking as an optional host-neutral surface once host client support stabilizes.

### Scope Guardrails for Future Releases
- **No unapproved autonomous release:** Automatic `git push`, tagging, or package publishing stays outside unguarded core flow execution; release actions remain gated behind an explicit human approval step or external user-run scripts.
- **Disciplined adapter roster:** Keep the built-in 11-adapter core focused on collaboration quality and recovery; treat additional official headless CLIs (for example `pi` or `cline`) as optional plugin adapters via `relaypass.adapters` entry points until sustained demand justifies core inclusion.
- **No hardcoded LLM judge in core:** Keep `relaypass` core vendor-neutral and zero-dependency; evaluation replay prioritizes deterministic mechanical checks and delegates any optional semantic scoring to user-configured adapters.

---

## Client & Transport Compatibility Matrix

Verification tiers are explicit and honest: **Protocol support** (the wiring exists on paper/spec), **Implemented** (code and offline tests exist), **Real-client verified** (exercised end-to-end against a real client), **Experimental** (usable but pending broader validation), and **Not yet available**. Roadmap intent is never treated as real-client compatibility proof.

| Surface | Transport / Protocol | Verification Tier | Notes |
| :--- | :--- | :--- | :--- |
| Local CLI/IDE stdio MCP hosts (e.g., Claude Desktop, Cursor, generic stdio clients) | stdio (`2025-03-26` / `2024-11-05`) | `Implemented` / `Real-client verified` | Local trusted-host surface |
| Generic Streamable HTTP MCP clients (`curl`/SDK/local HTTP) | Streamable HTTP (`2025-03-26`), Bearer auth, Origin check, async dispatch/poll/wait | `Implemented` | Covered by offline/integration tests |
| Remote Web MCP over OpenAI Secure MCP Tunnel | Streamable HTTP over a private tunnel | `Real-client verified` | Repository status, bidirectional mailbox, and decision read/submit were exercised. This does not verify other tunnel providers or all remote mutation routes. |
| Shared Collaboration Hub (`v1.9+`) | Local SQLite WAL + `JobStore` over one `--state-dir` | `Implemented` / `Real-client verified` | Mailbox and decision exchange exercised across local and Web MCP clients; see [Collaboration Hub](HUB.md). |
| Local Workbench (`v2.0.0`–`v2.4.6`) | Loopback HTTP, JSON, and SSE | `Implemented` / `Real-client verified` locally | Five views (Threads & Artifacts with one-click close-and-archive and stale prune preview, Inbox, Gate X-Ray with inline diff annotations & blocking-only rework submission, Lineage with `LineageDag` and parallel reviewer waves, Telemetry), `AttentionStrip` / `ActiveWorkersStrip`, evidence badges, bilingual `中文 / EN`, Light/Dark/System themes, and offline bundled assets under strict CSP; single-operator loopback use only. |
| Embedded MCP Apps UI (`SEP-1865`, `ui://`) | MCP Apps optional surface | `Not yet available` | Planned follow-up, not part of this release. |

---

## Explicit Non-Goals (Out of `relaypass` Core)

To keep relaypass reliable, auditable, host-neutral, and compliant, the following remain permanently outside `relaypass` core:

- **Unattended web UI scraping or browser DOM injection:** Automating clicks/typing inside third-party web apps or scraping web cookies to emulate an inference API is fragile and may conflict with provider terms of service.
- **Host client patching or unauthorized UI injection:** relaypass never modifies IDE/client binaries, injects unofficial runtime patches into third-party desktop apps, or couples core logic to a single host's proprietary extension internals.
- **Third-party relay servers:** relaypass never hosts or routes user code, diffs, or credentials through an external SaaS backend.
- **Heavy desktop GUI frameworks:** Native desktop wrappers (Electron/Tauri/Swift) belong in separate community projects consuming relaypass's local MCP or loopback read/approve APIs.

---

## Prior Art & Protocol References

Architecture choices in this roadmap build on official specifications and lessons from open-source multi-agent MCP and local-workbench projects:

- **Protocol & Private Tunnels:** [Model Context Protocol Specification](https://modelcontextprotocol.io) (Streamable HTTP `2025-03-26`), [MCP Apps (`SEP-1865`)](https://github.com/modelcontextprotocol/ext-apps), and OpenAI's official Custom MCP Server / Secure MCP Tunnel documentation.
- **Multi-Agent MCP Coordination Patterns:** `Dicklesworthstone/mcp_agent_mail` and `Dicklesworthstone/mcp_agent_mail_rust` (persistent agent mailbox, thread state, and file reservations); `Fanch-hui/codex-bridge` (web-to-local multi-agent approvals and session control); `rullerzhou-afk/codex-chatgpt-bridge` (strict directional separation and private tunnel security boundary); `PyModel/antigravity-mcp` (live CLI inventory discovery).
- **Local Workbench & Zero-Dependency UI Craft:** `ZiChuanLan/agent-purge` (zero-runtime-dependency native HTML/CSS/JS local console with pre-write diff previews, reversible snapshots, and honest capability boundaries); `keli-wen/cospan` (zero-runtime-dependency compact live task & flow views); `agentrq/agentrq` (lane-grouped tool-call trajectories and blocked-to-allow approval interactions).
