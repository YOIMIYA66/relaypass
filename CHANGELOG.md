# Changelog

All notable changes to `relaypass` (formerly `agent-relay`) are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.4.6] - 2027-01-01 — Fail-Closed Path-Scoped Decision Writeback & Workbench Review Prompts

### Added

- **Fail-Closed Path-Scoped Decision Writeback Verification (`relaypass/mcp_decision_git.py`, `relaypass/mcp_hub_decisions.py`, `relaypass/hub_decisions.py`, `relaypass/hub_store.py`, `relaypass/mcp_server.py`, #87):** Decoupled the reviewed commit (`review_target`) and scoped paths (`scope_paths`) from live repository `expected_head` via additive nullable SQLite columns (`decisions.review_target`, `decisions.scope_paths_json`). When unrelated forward commits advance `HEAD` after review, `relaypass_submit_decision` verifies inside the SQLite write lock that `review_target` is an ancestor of live `HEAD`, that `review_target..HEAD` has zero diff on `scope_paths`, and that neither the working tree nor index has dirty or untracked changes under `scope_paths` (rejecting symlinks, path traversal, `.git` paths, gitlink/submodule boundaries, and ticket-vs-caller `review_target`/`scope_paths` mismatches fail-closed), returning `verified_head`, `verified_review_target`, `head_verification_mode` (`"exact_head"` or `"scoped_paths"`), and `verified_scope_paths` while preserving bare `expected_head` exact-HEAD semantics and unchanged MCP tool counts (`hub-review=16`, `full=40`).
- **Decision Review Prompt Builder & Dual Copy Button (`relaypass/hub_workbench.py`, `relaypass/mcp_hub_decisions.py`, #86, #87):** Added `build_decision_review_prompt(...)` (supporting `cwd`, `expected_head`, `review_target`, `scope_paths`, and `authorize_writeback`) returned as `review_prompt` alongside `handoff_prompt` on `relaypass_request_decision`, and added a second `Copy writeback` button plus `target` metadata to Workbench snapshot decision cards.

## [2.4.5] - 2026-12-30 — MCP 2025-03-26 ToolAnnotations & Workflow-Guided Tool Descriptions

### Added

- **MCP `2025-03-26` `ToolAnnotations` (`relaypass/mcp_profiles.py`, `relaypass/mcp_tools.py`, #84):** Added explicit, fail-closed `annotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) to all 40 exported MCP tools rather than leaving clients on the MCP spec's destructive/open-world defaults. All 19 read-only tools maintain 1:1 parity with `mcp_policy._READ_ONLY_TOOLS` (`readOnlyHint=true, destructiveHint=false, idempotentHint=true, openWorldHint=false`), local Hub decision/review writeback tools declare `destructiveHint=false, openWorldHint=false` (with `idempotentHint=true` for `relaypass_submit_decision`, `relaypass_thread_update`, `relaypass_submit_review`, and `relaypass_request_revision`), destructive local job operations declare `destructiveHint=true`, backend CLI execution tools declare `openWorldHint=true`, and unknown tool names fail closed.
- **Workflow-Guided Decision Tool Descriptions & Refresh-Aware Hashing (`relaypass/mcp_hub_decisions.py`, `relaypass/mcp_hub_tools.py`, `relaypass/mcp_profiles.py`, #84):** Updated `relaypass_decisions`, `relaypass_thread_get`, and `relaypass_submit_decision` descriptions to surface the authorized atomic writeback loop directly inside `tools/list` (independent of whether a remote MCP client forwards `initialize.instructions`), and included `description` and `annotations` in `tool_catalog_snapshot()` so `relaypass tunnel doctor` flags `refresh_recommended: true` after metadata changes.

## [2.4.4] - 2026-12-29 — Atomic Decision Writeback, Cancellation & Commit-Range Diffs

### Added

- **Atomic Decision Writeback & Strict Idempotency (`relaypass/hub_decisions.py`, `relaypass/hub_store.py`, `relaypass/mcp_hub_decisions.py`, #82):** Extended `relaypass_submit_decision` and `HubStore.submit_decision` to optionally post the detailed review message (`message_body`, `message_sender`, `message_role`, `message_kind`, `artifact_refs`), cancel obsolete same-thread pending decision tickets (`cancel_decision_ids`), check `expected_head` inside the SQLite `BEGIN IMMEDIATE` write transaction, recompute thread state, and return read-back verification (`writeback_verified`, `deduplicated`, `verified_head`, `cancelled_decision_ids`) in a single atomic transaction. Persisted canonical request payloads (`decisions.idempotency_payload_json`, nullable additive migration) so exact retries deduplicate without re-running Git while conflicting payloads fail closed (`idempotency_conflict`).
- **Obsolete Decision Cancellation & Supersede (`relaypass/hub_decisions.py`, `relaypass/hub_cli.py`, `relaypass/mcp_hub_decisions.py`, #82):** Added `HubStore.cancel_decision`, CLI `relaypass hub decision-cancel <decision_id> [--by ...] [--reason ...] [--next-state ...]`, and `supersede_decision_ids` on `relaypass_request_decision` so superseded or obsolete pending decision tickets no longer wedge threads in `waiting_decision`.
- **Full-Thread Decision Summary (`relaypass/hub_decisions.py`, `relaypass/mcp_hub_decisions.py`, `relaypass/mcp_hub_tools.py`, #82):** Added `decision_summary` (`thread_state`, `pending_count`, `pending_decision_ids`, `pending_decision_ids_truncated`, `latest_decision`, `latest_resolved_decision` via full-thread SQL ordering) to `relaypass_thread_get(include_details=True)`.
- **MCP Review Workflow Instructions & Strict Commit-Range Diffs (`relaypass/mcp_server.py`, `relaypass/mcp_repo_tools.py`, `relaypass/mcp_remote_tools.py`, #82):** Added vendor-neutral `SERVER_INSTRUCTIONS` to MCP `initialize` responses reminding remote reviewers to complete authorized writeback and read-back verification, and added `head_ref` to `relaypass_repo_diff` (resolving both endpoints to undecorated full hex OIDs, independently checking `git cat-file -t == commit` to reject negated `^` refs and blob path collisions, and always separating revisions from paths with `--`) plus `resolve_head(cwd)`. Kept MCP tool counts unchanged (`hub-review=16`, `full=40`).

### Security & Policy

- **Fail-Closed Root Enforcement for Inherited Thread `cwd` & `job_id` (`relaypass/mcp_server.py`, `relaypass/mcp_tools.py`, `relaypass/mcp_hub_decisions.py`, `relaypass/hub_review.py`, #82):** Forwarded `policy.allowed_roots` to `relaypass_submit_decision` and `relaypass_request_decision`, validating both explicit and thread-inherited `cwd` paths inside the write lock before calling `resolve_head`, and validating explicit or thread-inherited `job_id` (`source_cwd` / `cwd`) fail-closed via `_load_and_check_job_roots` and reusing that verified job dict in `build_decision_context_packet(..., job=verified_job)` so transient metadata read errors cannot bypass root restrictions.

## [2.4.3] - 2026-12-21 — Residual Pre-Freeze Security, TOCTOU, Slot & Systemd Hardening

### Security & Policy

- **Eval Export YAML List, Inline Continuation & Multi-Word Path Redaction (`relaypass/eval_export.py`, #79):** Prevent ordinary YAML list items (`- demo`, `- password: |`) from falsely triggering unified-diff prefix stripping, redact indented continuation lines following inline credential values (`password: FIRST_ONLY\n  SECOND_ONLY`), and look ahead across multi-word space-containing path segments (`/opt/Shared Team Alpha/Finance/private.txt`) before stopping at prose/field boundaries.
- **Single-Parse `FlowSpec` Across Policy, Approval & Execution (`relaypass/mcp_policy.py`, `relaypass/mcp_server.py`, `relaypass/mcp_tools.py`, `relaypass/mcp_remote_tools.py`, `relaypass/mcp_async.py`, #79):** Share one request-scoped `FlowCache` across `check_tool_policy`, `approval_required_action`, direct `relaypass_flow_run`, and async `relaypass_dispatch(tool="relaypass_flow_run")` so concurrent TOML edits cannot bypass checked constraints.

### Fixed

- **Active-Slot Per-Entry Schema Validation (`relaypass/store.py`, #79):** Validate every `(job_id, slot)` entry (`dict`, positive int `pid`, optional field types) inside `_read_active_unlocked` before liveness checks so malformed entries fail closed (`active_slots_corrupt`) without overwriting `active.json`.
- **MCP Review Default Retry Reconciliation & `must_preserve` Replay Check (`relaypass/hub_store.py`, `relaypass/mcp_hub_tools.py`, #79):** Check merged `must_preserve` during `HubStore.record_external_review` idempotent replay (rejecting mismatches with `review_exists`), and reconcile default MCP review retries when `review_id` is omitted against matching unsynced Hub reviews before generating a new ID.
- **Tunnel Snapshot Isolation on Missing `profile.json` (`relaypass/tunnel.py`, #79):** Never use diagnostic `mcp_tools_snapshot.json` as an active `tool_profile` fallback when `profile.json` is absent alongside prior tunnel traces; require explicit `--tool-profile` and fail loudly on corrupt non-string `tool_profile` values.
- **Systemd `EnvironmentFile=` Unquoted Single-Path Syntax (`relaypass/tunnel_service.py`, #79):** Emit `EnvironmentFile=-<abs_path>` without surrounding quotes (valid under `systemd-analyze --user verify` for space-containing paths), preserving custom `%%` escaping and default `%h`.

## [2.4.2] - 2026-12-21 — Pre-Freeze Security, Gate, Lock & Resilience Hardening

### Security & Policy

- **Eval Export Multiline & Path Redaction (`relaypass/eval_export.py`, #76):** Redact YAML multiline block scalars (`|`, `|-`, `|+`, `>`, `>-`, `>+`, indent indicators, diff prefixes) and indented plain multiline continuations fail-closed, and sanitize quoted/space-containing paths without leaking trailing path segments.
- **Remote `relaypass_flow_run` Policy Enforcement (`relaypass/mcp_policy.py`, #76):** Validate resolved `FlowSpec` and `AgentSpec` plans (including inherited `.relaypass.toml` profiles) against `read_only`, `allowed_backends`, `require_worktree`, `disable_verify_cmds`, `verify_cmd_allowlist`, `require_approval`, and `resume_from` root provenance before executing any backend.
- **Flow Checkpoint Resource Isolation (`relaypass/mcp_policy.py`, #76):** Enforce `--allowed-roots` fail-closed on `relaypass://flow/<flow_id>` resources across both `resources/list` and `resources/read`, and reject unknown resource URI schemes when roots are restricted.
- **Mechanical Gate Re-Verification on `apply` & `accept` (`relaypass/hub_store.py`, `relaypass/hub_review.py`, `relaypass/apply.py`, `relaypass/runner_admin.py`, #77):** Keep mechanical failure states intact when external or Gate X-Ray reviews are recorded, and run shared `assert_job_mechanically_applicable` under `store.hold_job` before both `apply` and `accept` so patches with failed mechanical gates, failed enforced verification, or unresolved blocking reviews (`changes_requested` / `review_failed`) fail closed while preserving the worktree.

### Fixed

- **Flow DAG Failure & Pause Halting (`relaypass/flow.py`, #76):** Unified `StepResult.ok` and checkpoint `_stage_succeeded` on a single non-OK state set so `verify_failed`, `need_input`, `review_failed`, `budget_exceeded`, `changes_requested`, and `waiting_approval` stop downstream DAG layers immediately.
- **Unborn-Repo & Unscanned-File Content Gates (`relaypass/policy_content.py`, `relaypass/policy.py`, #76):** Detect unborn `HEAD` repos locale-independently (`symbolic-ref` + `show-ref`) and diff against git's empty tree so staged files are counted and secret-scanned before the initial commit; report oversized (>512 KiB) or unreadable files in `unscanned_files` and fail closed under `block_secrets=True`.
- **MCP HTTP `initialize` Session Lifecycle (`relaypass/mcp_http.py`, #76):** Allocate and emit `Mcp-Session-Id` only after `initialize` RPC validation succeeds.
- **File-Lock Live Holder Protection (`relaypass/process.py`, #77):** Evict a non-expired live lock for PID reuse only when both recorded and current process `born` timestamps are known and differ; unknown `born` timestamps no longer evict live locks.
- **Active-Slot Fail-Closed Reads & Locked Thread Pruning (`relaypass/store.py`, `relaypass/ui_hub_api.py`, `relaypass/hub_cli.py`, #77):** Treat `PermissionError`, `OSError`, or corrupt `active.json` fail-closed instead of returning `{}` or overwriting live slots, and hold `store.lock_path` across active-slot lookup and `hub.prune_threads` in both Workbench and CLI `thread-prune`.
- **Hub/Job External Review Dual-Write Recovery & Thread Binding (`relaypass/ui_api.py`, `relaypass/hub_store.py`, `relaypass/hub_review.py`, `relaypass/mcp_hub_tools.py`, #77):** Commit Hub SQLite before mutating `job.json`, derive deterministic per-wave `xray-*` review IDs for idempotent partial-failure retries while supporting subsequent default waves, make `record_external_review` and `apply_external_review_to_job` idempotent on exact replay, and reject cross-job `thread_id` bindings inside the write transaction.
- **Atomic `tunnel init` & `service-template` Escaping (`relaypass/tunnel.py`, `relaypass/tunnel_service.py`, #77):** Stage tunnel client initialization in a temp directory before swapping YAML/`profile.json` so failures preserve prior credentials and `tool_profile`, prevent silent widening to `full` when prior tunnel traces exist, emit `refresh_recommended` hints on profile switches, resolve custom `--env-file` paths to absolute paths, and escape literal `%` as `%%` in systemd `EnvironmentFile=` without doubling `$`.
- **Docs Sync (`skills/relaypass/SKILL.md`, `docs/ROADMAP.md`, #77):** Updated built-in `SKILL.md` capability summary to match `v2.4.x` (40 MCP tools, `--tool-profile`, Streamable HTTP, Hub, Workbench, Tunnel, and `eval export`).

## [2.4.1] - 2026-12-21 — Remote MCP Tool Profiles & Tunnel Doctor Refresh Hints

### Added

- **MCP Tool Surface Profiles (`relaypass/mcp_profiles.py`, `relaypass/mcp_policy.py`, `relaypass/mcp_server.py`, `relaypass/mcp_http.py`, `relaypass/tunnel.py`, #74):** Added optional vendor-neutral `--tool-profile {full,hub-review}` to `relaypass mcp` and `relaypass tunnel init`, enforced fail-closed across both `tools/list` and `tools/call` over stdio and Streamable HTTP. `full` (default) exposes all 40 tools; `hub-review` trims the exposed surface to 16 collaboration and read-only repository inspection tools (`relaypass_repo_*`, `relaypass_thread_*`, `relaypass_post_message`, `relaypass_inbox`, `relaypass_artifact_*`, `relaypass_decisions`, `relaypass_submit_decision`, `relaypass_submit_review`, `relaypass_request_revision`), reducing remote schema token overhead and blocking local execution/mutation tools.
- **Tunnel Doctor MCP Tool-Catalog Refresh Detection (`relaypass/tunnel_doctor.py`, #74):** Added an `mcp_tools` diagnostic check reporting `version`, `tool_profile`, `tool_count`, and deterministic SHA-256 `tools_hash` compared against a symlink-safe `mcp_tools_snapshot.json` baseline (without creating missing tunnel directories). When an upgrade or profile change modifies exported tools, `tunnel doctor` emits `status: "warn"` with `refresh_recommended: true` reminding operators to refresh the remote connector and start a new conversation.

## [2.4.0] - 2026-12-21 — Gate X-Ray Inline Diff Annotations, Flow Profile Refs, Cross-Platform Tunnel Templates & Eval Export

### Added

- **Gate X-Ray Inline Diff Annotations & Blocking-Only Rework Bridge (`relaypass/hub_store.py`, `relaypass/ui_api.py`, `relaypass/ui_server.py`, `web/`, #72):** Added additive SQLite `diff_annotations` persistence, authenticated Bearer+Origin Workbench routes (`POST /api/jobs/<id>/annotations`, `/annotations/delete`, `/annotations/submit-rework`), and bilingual (`中文 / EN`) Frosted Acrylic inline diff gutter composers + sticky `100cqi` annotation cards in both unified and split views. Open annotations support severity (`P0`–`P3`) and optional behavior tags (`gate_bypass`, `scope_creep`, `missing_validation`, `security_boundary`, `regression`, `other`) and submit atomically as a `CHANGES_REQUESTED` external review with a ready-to-copy blocking-only rework prompt.
- **Privacy-Sanitized Failure-Case Exporter (`relaypass/eval_export.py`, `relaypass eval export`, #72):** Added read-only, zero-dependency TraceDance-style failure capture extracting mechanical gate blocks, failed verification runs, blocking review findings, and human Gate X-Ray inline annotations into versioned `relaypass.failure_case.v1` JSONL/JSON with mandatory credential and local path/username scrubbing (`<WORKSPACE>`, `<HOME>`, `<STATE>`, `<PATH>`, `<USER>`), read-only WAL safety, and symlink/junction guards.
- **Flow Agent Profile References (`relaypass/flow_spec.py`, `relaypass/schemas_flow.py`, `docs/schemas/flow-spec.schema.json`, #70):** Allowed `[agents.<name>]` in `flow.toml` to reference `[profiles.<name>]` from `.relaypass.toml` / global config via `profile = "<name>"`. Explicit scalar/`allow`/`verify_cmds` keys override the profile while `deny` and `audit_logs` are strictly unioned (fail-closed) so protective rules cannot be dropped.
- **Cross-Platform Tunnel Supervision Templates (`relaypass/tunnel_service.py`, `relaypass/tunnel.py`, #71):** Added `relaypass tunnel service-template --platform {auto,launchd,systemd}` generating validated macOS `launchd` LaunchAgent `.plist` and Linux `systemd --user` `.service` templates (with `plistlib` verification, safe quoting, control-character/symlink rejection, `--output`, `--raw`, and zero embedded secrets) alongside existing Windows Task Scheduler + DPAPI support.

### Fixed

- **Diff Context Line Numbering (`web/src/components/DiffViewer.tsx`, #72):** Handled backend `kind === "context"` lines alongside `"ctx"` so context lines display accurate old/new line numbers and subsequent added/deleted line anchors never drift.
- **Windows 413 Socket Drain (`relaypass/ui_server.py`, #72):** Bounded error-response request draining to `2 * _MAX_BODY` (128 KiB) so Windows Winsock delivers `413 body_too_large` cleanly without intermittent `WinError 10054` TCP RST.
- **Cycle Self-Review Warning (`relaypass/validate.py`, #70):** Suppressed false self-review warnings on `cycle` steps that declare `reviewers = [...]`.

## [2.3.1] - 2026-12-18 — File-Lock PID-Reuse Deadlock Fix

### Fixed

- **File-Lock PID-Reuse Deadlocks (`relaypass/process.py`, #68):** Recorded the existing `get_process_born(pid)` creation timestamp inside `file_lock` metadata (omitted on platforms where unavailable) and validated it with `same_born()` in `_try_evict_stale()`. Stale lockfiles left behind by crashed holders whose PID is later reused by an unrelated or elevated/system process (including `stale_after=math.inf` locks such as `tunnel.py`'s `supervisor.lock`) are now evicted instead of deadlocking with `lock_timeout`. Legacy lockfiles without `born` retain existing `pid_alive` + `stale_after` behavior.

## [2.3.0] - 2026-12-18 — Multi-Role Flow Orchestration, Lineage DAG & Thread Lifecycle Ergonomics

### Added

- **Parallel Multi-Reviewer Cycles & Shared Flow Worktrees (#59):** Added optional `reviewers = [...]` to `run_cycle`, `FlowContext.cycle`, and `flow.toml` `cycle` steps (aggregating and deduplicating `P0`/`P1`/`P2` blocking findings tagged by reviewer while preserving backward compatibility with singular `reviewer`), plus `shared_worktree = true` (`<state_dir>/flows/<flow_id>/worktree`, reused across resumes while keeping parallel writers fail-closed).
- **Declarative Flow Approval Pause Points (#63):** Added `relaypass/flow_approval.py` and optional `require_approval` / `approval_summary` step fields backed by `HubStore` (`waiting_approval`), pausing idempotently until approved in the local Workbench Inbox and resumed.
- **Flow Agent Parity & Template Variable (#66):** Exposed `block_secrets`, `max_files_changed`, `max_diff_lines`, and `resume_reviewer` on `AgentSpec` / `agent()` / `flow.toml` / `docs/schemas/flow-spec.schema.json`, and added the `{{ worktree_path }}` step prompt template variable.
- **Workbench Evidence Badges, Attention Strip & Stale Fallback (#61):** Added `uncited` / `unverified` evidence badges (ignoring URLs and `PR #N`, verified only against loaded catalogs), prioritized `AttentionStrip` (`decision > approval > failure > review > stuck`), and `Promise.allSettled` polling with per-source `Stale` badges.
- **Worker Liveness & Compact Mode Tabs (#64):** Added tri-state `_worker_alive` detection (`Worker Lost` / `进程离线`) reusing `store.active_slots()` and `is_job_stale_running()`, task-labeled `ActiveWorkersStrip`, and slim horizontal tabs for `?mode=compact`.
- **Lineage DAG & Parallel Reviewer Waves (#65):** Grouped parallel sibling reviewers via `review_group` (stopping `ui_telemetry.py` from mislabeling them as `rereview`), added `LineageDag` and side-by-side parallel timeline cards in `LineageView`.
- **One-Click Close & Archive + Stale Thread Soft-Archive (#67):** Added `HubStore.prune_threads` (soft-archive only; fail-closed skips `waiting_decision`, `waiting_approval`, pending decisions/approvals, active job slots, and malformed timestamps), CLI `relaypass hub thread-close --archive` and `relaypass hub thread-prune --older-than-days N [--cwd] [--keep-state] [--dry-run]`, authenticated `POST /api/threads/<id>/close-archive` and `POST /api/threads/prune`, plus the Workbench one-click **Close & archive** button and inline **Archive stale** live preview drawer.

### Fixed

- **Short-Viewport Workbench Overflow (#60):** Contained `must_preserve` strip and sub-tabs inside `ThreadsView` and shell panes on short viewports without clipping dropdown menus.
- **Global `time.sleep` Test Flake (#66):** Bound `_sleep = time.sleep` in `relaypass/flow_worktree.py` so monkeypatching in `tests/test_flow_shared_worktree.py` no longer intercepts Python 3.12 `subprocess.Popen._wait` polls.

## [2.2.0] - 2026-12-17 — Verified Hub Artifacts, Tunnel Doctor & Frosted Acrylic Bilingual Workbench

### Added

- **Verified Hub Artifacts & Thread Lifecycle/Search (Phase 1):** Immutable SHA-256 artifact storage (`<state_dir>/hub_artifacts/`) with ordered multipart staging (up to 512 KiB per chunk, 2 MiB total), MCP tools `relaypass_artifact_put/get/list` and `relaypass_thread_update` (40 MCP tools total; 17 Hub tools), Hub CLI `artifacts`, `artifact-get`, `thread-close`, `thread-archive`, and literal substring thread search (`--query`, `--cwd`, `--include-archived`).
- **Tunnel Diagnostics & Auto-Reload (Phase 1):** Added `relaypass tunnel doctor` (profile, binary, live help-flag probe, roots, DPAPI/env credential presence, proxy source, and daemon health without echoing secrets) and `add-root` / `remove-root --apply-restart`.
- **Authenticated Workbench Hub APIs (Phase 1):** Token-protected `/api/threads`, `/api/threads/<id>`, `/api/artifacts/<id>` (redacted before slicing; binary metadata-only), `/api/inbox?status=pending|resolved|all`, `/api/tunnel`, `POST /api/threads/<id>/archive|state`, and SQLite `hub_revision` SSE triggers.
- **Componentized Bilingual Frosted Acrylic Workbench (Phase 2):** Rebuilt the local `relaypass ui` frontend under `web/` (`Vite` + `React` + `TypeScript` + `Tailwind CSS` + `Lucide`) and compiled it offline into `relaypass/ui_assets/` (`index.html`, `styles.css`, `app.js`) with zero Python runtime dependencies, zero CDN assets, and strict `style-src 'self'` CSP compliance. Includes all five views (**Threads & Artifacts**, **Inbox** with pending/resolved history, **Gate X-Ray**, **Lineage**, **Telemetry** SVG charts), a **Private Tunnel & Authorized Roots** sidebar dock, Unified/Split diff viewer, `Cmd/Ctrl+K` native `<dialog>` Command Palette, live `中文 / EN` toggle, and Light/Dark/System theme switching.

### Changed

- Split `adapters/qoder.py`, `adapters/agy.py`, `schemas.py`, `cli.py`, and `hub_store.py` into focused companion modules while preserving public imports and keeping every module well within the 600-line ceiling.
- Consolidated `relaypass/ui_assets/` from separate legacy JS scripts to a single offline module bundle (`app.js` + `styles.css` + `index.html`).

## [2.1.0] - 2026-12-17

### Added

- Configure a private stdio connection with `relaypass tunnel`. Load project directories from a validated `mcp --allowed-roots-file` and combine them with repeated `--allowed-root` flags.
- Enable desktop alerts for new decisions and approvals with `watch --notify` or `ui --notify`.

### Fixed

- Backend statistics count worker jobs consistently. First-pass rates use recorded gate and review evidence and remain unavailable without eligible jobs.
- Lineage shows `GATE_PASSED` for successful gates without a verdict. The workbench stays loopback-only and drops the ineffective `--allow-non-loopback` flag.

### Changed

- Separated async task storage, worker prompt preparation and stats formatting from their callers while preserving existing public imports.

## [2.0.0] - 2026-12-16 — Gate-First Local Workbench

### Added

- **Gate-First Local Workbench (Phase 1):** `relaypass ui` serves the offline Decision & Approval Inbox and Gate X-Ray Diff Inspector. The workbench preserves JobStore and HubStore ownership, requires explicit confirmation for Apply/Revert, and keeps its JSON/SSE interface on loopback.
- **Cycle & Rework Lineage and Grounded Telemetry (Phase 2):** See recorded rounds, warm re-reviews, blocking/advisory findings, and cumulative `must_preserve` constraints. Telemetry uses `collect_stats` with date-window and backend filters; unrecorded values remain unavailable.
- **Workbench guide and regression coverage:** Documents local startup, security, and the read-only Lineage and Telemetry routes; adds synthetic state and HTTP coverage. Embedded MCP Apps remain out of scope.

## [1.9.2] - 2026-12-15 — Audit Hardening for Async MCP, IPv6 HTTP Binding, Repo Diff/Read Safety & Hub Consistency

### Fixed
- **Async MCP handle leak & multi-round idempotency isolation (`relaypass/mcp_async.py`)**: moved startup `running` status and `task_started` persistence inside `try...finally` so disk failures never leak live handles (`task_already_running` deadlock); verified the target task record still matches `idempotency_key` and `tool` so replaying an older key after a newer round overwrote `task.json` fails closed with `idempotency_conflict`; switched JSONL event loading/counting from `.splitlines()` to `.split("\n")` so Unicode line/paragraph separators (`U+2028`/`U+2029`) inside JSON payloads cannot split records.
- **External review job locking, cumulative invariants & approval state transitions (`relaypass/mcp_hub_tools.py`, `relaypass/hub_store.py`)**: serialized external reviews per job via `JobStore.hold_job(..., op="external review")` and prechecked corrupt non-list `external_reviews` fields before writing SQLite; merged thread-level cumulative `must_preserve` invariants into `external_reviews`, `job.last_review`, and `rework_prompt`; fixed multi-ticket `decide_approval()` so rejecting any pending ticket immediately transitions a `waiting_approval` thread to `needs_revision` regardless of approval order.
- **Remote HTTP IPv6 binding & read-only repo hardening (`relaypass/mcp_http.py`, `relaypass/mcp_repo_tools.py`)**: added `_McpIPv6HTTPServer` (`AF_INET6`) so literal IPv6 hosts such as `::1` bind cleanly alongside IPv4; replaced unbounded `target.read_bytes()` with bounded `stream.read(MAX_READ_FILE_BYTES + 1)` to close the stat-to-read TOCTOU window; passed `--no-ext-diff --no-textconv` on read-only `repo_diff` to prevent local external diff/textconv helpers from running.
- **Workbench review deduplication & cross-page job lookup (`relaypass/hub_workbench.py`, `relaypass/hub_cli.py`)**: excluded `blocking_findings` from the Advisory findings list on review cards so blocking items are not displayed twice; resolved thread `exec_state` via `_linked_exec_state()` when a linked older job falls outside the top-`limit` jobs page.

## [1.9.1] - 2026-12-14 — Read-Only Decision Inspection (`relaypass_decisions`) & Enriched Thread Details

### Added
- **Read-only `relaypass_decisions` MCP tool (`relaypass/mcp_hub_tools.py`, `relaypass/mcp_policy.py`)**: allows local and remote MCP callers (including `read_only=True` sessions) to fetch a single decision ticket by `decision_id` or list/filter decision tickets by `thread_id` and `status` (`pending`/`resolved`), returning full `question`, `options`, `context_packet`, `diff_excerpt`, and `must_preserve` fields; brings the MCP server surface to 36 tools.
- **Decision & review details on `relaypass_thread_get` (`relaypass/mcp_hub_tools.py`)**: `relaypass_thread_get(include_details=True)` now returns bounded `decisions` and `reviews` lists alongside existing summary counts and `exec_state` so remote clients can inspect pending decision tickets in a single call, while `include_details=False` preserves the compact response shape.

### Fixed
- **Collaboration Hub documentation parity (`docs/HUB.md`, `docs/MCP.md`, `README.md`)**: documented `relaypass_decisions` and `relaypass_approvals`, updated the MCP tool count to 36, and removed the stale `relaypass_release_reservation` table entry.

## [1.9.0] - 2026-12-14 — Shared Multi-Agent Collaboration Hub, External Reviewer Loop, Local Approval Gate & Read-Only Workbench Prototype

### Added
- **Local SQLite WAL Collaboration Hub (`relaypass/hub_store.py`)**: pure-stdlib `sqlite3` WAL store (`<state_dir>/hub.db`) strictly separating **Collaboration State** (`open`, `planning`, `needs_context`, `waiting_decision`, `waiting_approval`, `needs_revision`, `approved`, `closed`) from `JobStore`'s **Execution State**, supporting threads, monotonic idempotent mailbox messages (`idempotency_key` + cursor pagination), structured decision tickets (`<= 50 KB` context packet + `must_preserve` propagation), authoritative external review records linked by `job_id`, local approval tickets, and advisory file reservations.
- **First-class External Reviewer Bridge & Decision Context Packets (`relaypass/hub_review.py`)**: `normalize_external_review()` (with fail-closed contradictory-`PASS` blocking guard reusing `extract_blocking_findings`), `apply_external_review_to_job()` (syncing `last_review`, job state, and best-effort `events.jsonl`), `build_external_rework_prompt()` (blocking-only rework excluding `P3`/`LOW` advisories plus `must_preserve` invariants), and `build_decision_context_packet()` (bounded, secret-redacted job/repo context + diff excerpts).
- **12 Collaboration Hub & External Reviewer MCP Tools (`relaypass/mcp_hub_tools.py`, `docs/HUB.md`)**: expanded the built-in MCP server to 35 tools with `relaypass_thread_create`, `relaypass_thread_list`, `relaypass_thread_get`, `relaypass_post_message`, `relaypass_inbox`, `relaypass_request_decision` (with automatic redacted context & wake-up handoff prompt), `relaypass_submit_decision`, `relaypass_submit_review`, `relaypass_request_revision`, `relaypass_approve`, `relaypass_approvals`, and `relaypass_reserve_files`.
- **Human-in-the-Loop Local Approval Gate (`--require-approval`, `relaypass/hub_cli.py`)**: `relaypass mcp --require-approval` pauses high-risk remote mutations (`relaypass_apply`, `relaypass_revert`, non-worktree worker writes, unapproved `verify_cmds`) as durable `waiting_approval` tickets resolved locally via `relaypass approve <id>` / `relaypass reject <id>` and surfaced in `relaypass watch` when `hub.db` is present.
- **Early Internal Read-Only Workbench Prototype (`relaypass/hub_workbench.py`, `relaypass hub snapshot`)**: offline single-file HTML5 + normalized JSON inspection console (`relaypass hub snapshot --format html|json [--output PATH] [--raw]`) displaying dual Collaboration/Execution state badges, prioritized `waiting_decision` / `waiting_approval` inbox cards with copyable local CLI & wake-up prompts, external review blocking findings, and XSS-escaped diff evidence with zero runtime dependencies and zero CDN assets.

## [1.8.0] - 2026-12-14 — Remote Streamable HTTP MCP, Caller Policy Locks, Async Delegation & Bounded Repo Context

### Added
- **Zero-dependency Streamable HTTP MCP transport (`relaypass/mcp_http.py`, `relaypass mcp --transport http`)**: pure-stdlib `ThreadingHTTPServer` implementing MCP `2025-03-26` (`POST /mcp`, SSE `notifications/progress` streaming, `Mcp-Session-Id` lifecycle + `DELETE`, `GET /health` readiness probe), mandatory constant-time Bearer token auth (`--token` / `--token-env` / auto-generated 32-byte token, `--allow-no-auth` restricted to loopback), and `Origin` DNS-rebinding protection (`--allowed-origin`).
- **Fail-closed MCP caller policy locks (`relaypass/mcp_policy.py`)**: server-side `--allowed-root` / `--allowed-roots` (canonical path & symlink/junction escape blocking across tool args, persisted jobs, and `relaypass://job/*` resources), `--allowed-backend`, `--require-worktree`, `--read-only`, `--disable-verify-cmds`, `--verify-cmd-allow`, and `audit_mcp_policy()` diagnostics wired into `run_doctor()`.
- **Non-blocking async MCP delegation & stale-running reconciliation (`relaypass/mcp_async.py`, `relaypass/store.py`)**: `relaypass_dispatch` returns `task_id`/`job_id` immediately and supports optional disk-persisted `idempotency_key` deduplication (`deduplicated: true` on matching replays, fail-closed `idempotency_conflict` on payload mismatch); `relaypass_poll` and bounded `relaypass_wait` (`<= 25s`) return incremental cursor-paginated phase events, honest `elapsed_ms`, gate details, and bounded diff excerpts without hitting remote HTTP timeouts, with aligned terminal states (`completed`/`failed`/`aborted`/`cancelled`); `JobStore.reconcile_job()` / `reconcile_stale_jobs()` and `relaypass doctor --fix` safely transition externally killed `running`/`cancelling` job records to `aborted`/`cancelled`. Upgraded `docs/ROADMAP.md` with architecture DoD criteria, split execution/collaboration state model, single-source-of-truth authority matrix, and a client/transport compatibility matrix.
- **Bounded read-only repository context tools & MCP parity (`relaypass/mcp_repo_tools.py`, `relaypass/mcp_remote_tools.py`, `docs/REMOTE_MCP.md`)**: added `relaypass_repo_status`, `relaypass_repo_diff`, `relaypass_repo_read` (root-confined, UTF-8 byte-capped, reusing `_SECRET_RULES` secret redaction, option-injection and binary/size guards), `relaypass_stats`, and `relaypass_validate`; aligned `relaypass_start`/`cycle`/`review` schemas with `worktree_mode`, `protect_default_branch`, `block_secrets`, `max_files_changed`, `max_diff_lines`, `resume_reviewer`, and `job_id`; documented OpenAI Secure MCP Tunnel and Cloudflare Named Tunnel workflows.
- **Smart `worktree_mode` & default-branch protection (`relaypass/policy_worktree.py`, PR #45)**: added `--worktree-mode {never,auto,always}` and `--protect-default-branch` across CLI, `.relaypass.toml`, and JSON Schemas.
- **Qoder `context_window` flag & transcript verification (`relaypass/adapters/qoder.py`, PR #47)**: optional integer `context_window` forwarded via `--context-window` with native transcript `contextWindow` verification.

### Fixed
- **Explicit `## Findings` review parsing (`relaypass/core.py`, PR #48)**: scoped `extract_findings()` to explicit `## Findings` sections so summary/context bullets never trigger false-positive contradictory-`PASS` verdicts.

## [1.7.1] - 2026-12-14 — Qoder Partial Timeout Telemetry, Streaming Turn Brake & Start/Reply Rework Stats

### Added
- **Streaming `line_stop_predicate` in `relaypass/process.py`**: `run_cli()` now accepts an optional `line_stop_predicate` callback for early streaming termination and records the trigger in `RunOutput.stopped_reason` (cleanly tearing down the process tree).
- **Qoder partial timeout telemetry & `max_turns` brake (`relaypass/adapters/qoder.py`)**: tracks deduplicated `assistant_turns`, `tool_calls`, `last_tool`, and `stdout_bytes` by `message.id` so timed-out or interrupted rounds preserve partial diagnostic telemetry; adds `run_round(..., max_turns=...)` streaming turn-budget brake backed by `line_stop_predicate`.

### Fixed
- **Rework telemetry coverage (`relaypass/stats.py`)**: extended `REWORK_KINDS` to include `start` and `reply` rounds alongside `fix` / `worker` so rework statistics accurately reflect reply-driven follow-up turns.

## [1.7.0] - 2026-12-14 — Rework Efficiency, Gate Resilience & Concurrency Scaling

### Added
- **Security-key `.git/config` fingerprinting**: added `relaypass/policy_gitconfig.py` to hash only security-relevant keys in shared `.git/config` (`core.hooksPath`, `core.excludesFile`, `core.fsmonitor`, `core.sshCommand`, `core.pager`, `core.autocrlf`, `core.symlinks`, `core.filemode`, `core.bare`, `core.worktree`, `core.editor`, `core.askpass`, `core.gitproxy`, `core.attributesfile`, `include.*`, `includeIf.*`, `filter.*`, `diff.*`, `credential.*`, `url.*`, `http.*`, `alias.*`, `remote.*.{url,pushurl,fetch,proxy}`, and the active branch's own `branch.<current>.*` section) while ignoring benign concurrent `[branch "<other>"]` writes and keeping per-worktree `config.worktree` strictly raw-hashed.
- **Configurable `max_concurrent` via env & config**: added `RELAYPASS_MAX_CONCURRENT` env override (strict integer `>= 1`, default `4`) across `JobStore` and `resolve_config`, documented in `relaypass/schemas.py` and `docs/schemas/relaypass-config.schema.json`.
- **Blocking-findings & prompt efficiency primitives**: added `extract_findings`, `extract_blocking_findings` (keeping `P0/P1/P2/BLOCKER/HIGH/MEDIUM`, strictly excluding `P3`/`LOW`), `build_prior_review_block`, and `build_rereview_prompt` in `relaypass/core.py`; upgraded `build_worker_prompt` to inject `verify_cmds`, Fail-Fast preflight & clean-workspace hygiene rules, and full scope restatement (`allow_globs`/`deny_globs`/`audit_logs`/`forbid_commit`/`verify_cmds`) on `reply` rounds; added `prior_review_block` and anti-goalpost-shifting rules to `build_reviewer_prompt`.
- **Capability-gated warm Stage 2 re-review, trailer clarification & `gate_details`**: added `BackendAdapter.supports_reviewer_resume` (default `False`; enabled on `QoderAdapter`), `relaypass/runner_rereview.py` incremental fix diff & session lookup, `--resume-reviewer` / `--no-resume-reviewer` on `review` and `cycle`, automatic single cold-review fallback on degradable errors, 1-turn `readonly` trailer clarification (`kind="review_clarify"`) with contradictory-PASS fail-closed guard, `resuming` on `review_started` events, blocking-only auto-fix feedback, and `gate_details` (`in_scope_files` / `out_of_scope_files`) on `gate_failed` payloads.

## [1.6.0] - 2026-12-13 — Content & Secret Gates, Preflight Validation, Flow DAG Graphs, Phase Watch & SARIF 2.1.0

### Added
- **Mechanical content & secret gates**: added `relaypass/policy_content.py` enforcing `--max-files-changed`, `--max-diff-lines`, and opt-in `--block-secrets` (high-confidence secret pattern scanning on newly added diff lines and untracked files without leaking matched secret values) across `start`, `reply`, `cycle`, `.relaypass.toml` profiles, and JSON Schemas.
- **Unified static preflight & DAG visualization**: added `relaypass validate <FILE> [--target auto|config|flow|job] [--strict] [--raw]` (`relaypass/validate.py`, combining Draft 2020-12 schema checks with flow/config semantic checks and advisory warnings) and `relaypass flows graph <FILE> [--format ascii|mermaid|json] [--raw]` (`relaypass/flow_graph.py`).
- **Phase-aware live watch & SARIF 2.1.0 audit reports**: automatically persists job lifecycle phase events to `<job_dir>/events.jsonl` via `attach_events_log`, surfaces `PHASE` and telemetry in `relaypass watch` plus single-job tracking (`relaypass watch --job <job_id>`), and adds `relaypass report <job_id> --format sarif` (`relaypass/report_sarif.py`) for GitHub Code Scanning and IDE problem matchers.

### Changed
- **Core module modularity**: extracted `relaypass/policy_verify.py` from `relaypass/policy.py` and `relaypass/runner_cycle_review.py` from `relaypass/runner_cycle.py` with full backward-compatible re-exports to maintain generous headroom below strict zero-debt file limits.

## [1.5.0] - 2026-12-13 — Local Telemetry, IDE JSON Schemas & Fine-Grained Phase Progress

### Added
- **Local execution telemetry (`relaypass stats`)**: `relaypass/stats.py` summarizes persisted `jobs/` and `flows/` with `--days`, `--backend`, `--format json|markdown|csv`, `--output`, and `--raw` (total jobs/flows/rounds, job & round gate pass rates, rework rate, avg/median/p95 duration, per-backend credits & USD spend, and normalized top gate violations), skipping corrupt or linked entries fail-closed.
- **Pure-stdlib JSON Schemas (`relaypass schema`)**: `relaypass/schemas.py` generates Draft 2020-12 JSON Schemas for `.relaypass.toml` (`config`), declarative `flow.toml` (`flow`), and persisted `job.json` (`job`), ships a stdlib validator, and publishes static IDE schemas (`docs/schemas/relaypass-config.schema.json` and `docs/schemas/flow-spec.schema.json`) to GitHub Pages for native VS Code / Cursor / Zed TOML autocomplete and validation.
- **Fine-grained phase progress streaming**: added lifecycle phase events (`worker_started`, `gate_checked`, `verify_started`, `verify_completed`, `review_started`, `review_completed`, `fix_round_started`, `completed`) wired into CLI `--stream-events` NDJSON on `start`/`reply`/`review`/`cycle` stderr (with zero stdout corruption) and monotonic intermediate MCP `notifications/progress` ticks (`1..95`) for `relaypass_start`, `relaypass_reply`, `relaypass_review`, `relaypass_cycle`, and `relaypass_flow_run`.

## [1.4.0] - 2026-12-13 — Shell Completions, Doctor Auto-Fix, Compatibility Matrix & MCP Flow Runner

### Added
- **Dynamic shell completions**: `relaypass completions bash|zsh|powershell` generates scripts from the live CLI parser, with raw output for direct evaluation and an optional JSON envelope.
- **Fail-closed doctor auto-fix**: `relaypass doctor --fix` safely repairs missing state directories, stale active slots, and corrupt probe caches; `--fix-dry-run` previews changes without remediation writes.
- **Compatibility matrix**: `docs/COMPATIBILITY.md` and the static docs site summarize backend transport, resume, role isolation, effort, and verification support.
- **MCP flow runner**: the 15-tool MCP server adds `relaypass_flow_run` and checkpoint resources at `relaypass://flow/<flow_id>`.

### Fixed
- **Doctor remediation hardening**: corrupt probe-cache inspection and removal now share the probe cache lock, and doctor diagnostics reuse the remediation slot-liveness check.

## [1.3.0] - 2026-12-13 — Init Wizard, Live Watch Dashboard & Static Docs Site

### Added
- **Project init wizard**: `relaypass init` previews or writes a starter `.relaypass.toml` plus optional Claude Desktop, Cursor, or generic MCP client configuration.
- **Live watch dashboard**: `relaypass watch` renders active slots, recent jobs, and flow checkpoints as an ANSI-aware terminal table or NDJSON snapshots.
- **Zero-dependency static docs site**: `scripts/build_docs_site.py` builds searchable offline HTML from repository Markdown, with an opt-in GitHub Pages workflow.

### Fixed
- **Init and docs hardening**: init rejects linked output ancestors and conflicting output arguments; docs links resolve to repository files and duplicate heading anchors match GitHub.

## [1.2.0] - 2026-12-13 — Full-Spec MCP, Declarative TOML DAGs & Built-In Benchmarks

### Added
- **Full-spec MCP surface**: added `resources/templates/list`, three built-in workflow prompts through `prompts/list` / `prompts/get`, and opt-in `_meta.progressToken` `notifications/progress` streaming for tool calls.
- **Declarative TOML DAG workflows**: added validated run/cycle/synthesize specifications, deterministic topological execution, Mermaid previews, checkpoint resume, and `relaypass flows run FILE` with NDJSON events and bounded workers.
- **Reproducible zero-credit benchmarks**: added `relaypass bench` for probe-cache, snapshot-v2, and fake gated-cycle measurements with JSON or GitHub Flavored Markdown output.

### Fixed
- **Flow fan-out and rendering**: synthesis votes now honor `max_workers`, and duplicate `depends_on` entries are deduplicated without changing declaration order.

## [1.1.0] - 2026-12-13 — MCP Resources, Flows CLI & User Guides

### Added
- **MCP `relaypass_report` tool & MCP Resources (`relaypass/mcp_resources.py`, `relaypass/mcp_tools.py`, `relaypass/mcp_server.py`)**: expanded the built-in stdio MCP server to 14 tools by adding inline `relaypass_report`, advertised `resources` capabilities, and added `resources/list` (up to 50 recent jobs) and `resources/read` (`relaypass://job/<job_id>` JSON and `relaypass://job/<job_id>/report` Markdown) with strict `JOB_ID_RE` validation.
- **Flow checkpoint administration CLI (`relaypass/flows_admin.py`)**: added `relaypass flows list [--limit N]`, `relaypass flows show FLOW_ID` (with `resume_hint`), and fail-closed `relaypass flows prune [--keep-last N] [--older-than-days D] [--dry-run]` with symlink/junction containment guards.
- **Guides & ready-to-copy examples (`docs/MCP.md`, `docs/FLOW.md`, `examples/`)**: added dedicated MCP server and `relaypass.flow` user guides, ready-to-copy Claude Desktop / Cursor / generic stdio configs, and a runnable offline `examples/flow_resume.py` demo using the built-in `fake` backend.

## [1.0.0] - 2026-12-11 — MCP Server, Flow Resume, Audit Reports & Stable Release

### Added
- **Zero-dependency built-in Stdio MCP server**: `relaypass mcp` exposes 13 tools through `relaypass/mcp_server.py` and `relaypass/mcp_tools.py`, supporting both NDJSON and `Content-Length` JSON-RPC 2.0 framing while keeping stdout transport-clean.
- **Atomic DAG checkpoint/resume and structured events**: `relaypass.flow` supports `resume_from=<flow_id>` checkpoints plus NDJSON or optional TTY ANSI event streaming through `relaypass/events.py`.
- **Standalone audit reports**: `relaypass report JOB_ID [--format html|markdown] [--output PATH] [--raw]` renders persisted jobs as Markdown or fully offline single-file HTML5 through `relaypass/report.py`.

### Changed
- **Stable release and packaging**: marked the project Production/Stable, added a clean asset-free PyPI description (`docs/PYPI.md`), modularized CLI parser construction into `relaypass/cli_parsers.py`, and upgraded GitHub Actions to `upload-artifact@v5` / `download-artifact@v5`.

## [0.9.0] - 2026-12-11 — Probe Cache, Safe Apply, Budget Guards & Plugin API

### Added
- **Binary-fingerprint probe cache (`relaypass/probe_cache.py`)**: locked atomic `probe_cache.json` keyed by `(binary_path, st_size, st_mtime_ns)` with automatic invalidation on CLI upgrades and `--no-cache` opt-out on `relaypass probe` / `relaypass doctor` (real Windows benchmark: 19.8x faster all-11 warm probe, 183x faster on 6 installed CLIs).
- **Fail-closed `relaypass apply` & multi-worktree overlap detection (`relaypass/apply.py`)**: `relaypass apply JOB_ID [--check] [--no-3way] [--target-cwd DIR] [--accept]` runs `git apply --check` before touching target files; `--check-overlaps JOB1 JOB2 ...` detects touched-file collisions across parallel worktrees.
- **Mechanical cycle budget circuit breakers (`--max-credits`, `--max-cost-usd`)**: halts `relaypass cycle` cleanly before launching extra review/fix rounds when cumulative credits or USD cost reach the configured limit (`state="budget_exceeded"`, exit code `6`).
- **External adapter plugin API (`entry_points("relaypass.adapters")`)**: lazy third-party adapter discovery via Python standard `importlib.metadata.entry_points`, strictly forbidding shadowing built-in official adapters.
- **Standardized live E2E conformance harness (`scripts/live_e2e.py`)**: deterministic throwaway canary repo runner for two-turn read-only and optional `--mode worktree` verification, emitting sanitized JSON/Markdown reports.

### Changed
- **Snapshot v2 batching (`relaypass/policy.py`)**: collapsed HEAD and working-tree status into `git status --porcelain=v2 --branch -uall -z`, cutting `capture_snapshot()` to `<= 3` git calls (`<= 4` with `deny_globs`).
- **PyPI-first README & self-hosted PyPI badge**: upgraded `README.md` / `README.zh-CN.md` with `pip install relaypass` / `uvx relaypass doctor`, `docs/assets/badges/pypi-relaypass.svg`, Mermaid architecture/gate diagram, and comparison table.

## [0.8.0] - 2026-12-11 — Doctor CLI, PyPI OIDC & Verified Copilot/Kiro E2E

### Added
- **`relaypass doctor` one-shot diagnostics (`relaypass/doctor.py`)**: inspects Python/packaging runtime, Git/`--worktree` readiness, state directory writability/lock/`active.json`/live-vs-stale slots/disk usage, and concurrent backend availability in one JSON report with actionable recommendations (`exit 0` on `ok`/`warn`, `1` on `fail`).
- **PyPI OIDC Trusted Publishing & signed release assets (`.github/workflows/release.yml`, `docs/PUBLISHING.md`)**: builds and verifies wheel + sdist (`twine check --strict`, `py.typed`/`__main__.py` checks, `SHA256SUMS.txt`), attaches all three assets to GitHub Releases, and provides a safely gated zero-token `publish-pypi` job (`environment: pypi`, `id-token: write`, `pypa/gh-action-pypi-publish@release/v1`).
- **Self-hosted README badges (`docs/assets/badges/`)**: replaced external `img.shields.io` static badges with self-hosted `flat-square` SVGs to avoid third-party proxy timeouts.

### Fixed
- **`kiro-cli` ACP `stream-json` protocol & credits (`relaypass/adapters/kiro.py`)**: added native parsing for `kiro-cli 3.7.1` ACP `data` envelopes (`runStarted`, `metadata.data.sessionId`, `sessionUpdate.data.update`, `runFinished.data.finalText`, fail-closed status/error checks, and `meteringUsage` credit propagation) while retaining flat-event test compatibility.

### Verification
- Upgraded **`copilot`** (`1.0.124`) and **`kiro`** (`kiro-cli 3.7.1`) to **Verified end-to-end** (four end-to-end verified official backends alongside `agy` and `qoder`), validated via live two-turn `--role readonly` `start` + native session `reply` smoke runs with mechanical gate checks.

## [0.7.0] - 2026-12-11 — Performance, Core Prune & Zero-Debt Architecture

### Added
- **Fail-closed job pruning**: added the `relaypass prune` CLI subcommand and `relaypass.prune.prune_jobs()` API with `--keep-last`, `--older-than-days`/`--max-age-days`, and `--dry-run`; active slots, live worktrees, running/cancelling states, recent unreadable directories, symlinks, and read-only Windows files are handled safely.
- **Packaging and contributor tooling**: added the `python -m relaypass` module entry point (`relaypass/__main__.py`), PEP 561 `relaypass/py.typed` marker, `.gitattributes` LF policy, PEP 639 PyPI metadata, `CONTRIBUTING.md`, `SECURITY.md`, and structured GitHub Issue/PR templates.
- **CI `lint-and-build` gate**: runs `scripts/check_limits.py`, `ruff check`, full-package Linux and Windows `mypy`, and `python -m build` wheel/sdist artifact verification.

### Changed
- **Hot-path performance**: made the adapter registry lazy and thread-safe (`relaypass/adapters/__init__.py`, loading zero provider submodules on import), parallelized `probe_backends()` and the three-way `agy`/`qoder` `probe()` subprocesses, and batched `git rev-parse` plus concurrent read-only git queries in `capture_snapshot()` for approximately 3x faster snapshots and 30% faster Windows CI.
- **Zero-debt architecture decomposition**: extracted `relaypass/adapters/_stream.py` (315 fewer effective lines across six adapters), `relaypass/policy_worktree.py`, and an acyclic five-module `runner` layout (`runner`, `runner_common`, `runner_admin`, `runner_cycle`, `runner_worker`), clearing `FILE_RATCHET` and `FUNCTION_RATCHET` to `{}`: all modules are at most 600 effective lines, all functions at most 120 effective lines, with zero Ruff per-file ignores and zero `mypy` errors.
- **Themed release automation**: `.github/workflows/release.yml` now derives release titles (`vX.Y.Z — <Theme>`) from `CHANGELOG.md` headings or annotated tag subjects.

### Fixed
- **Cancelling-state parity**: added the `_reject_cancelling` guard to `accept_job`, matching `reply_job` and `review_job`.

## [0.6.0] - 2026-12-11

### Added
- **Six new official headless CLI backend adapters**, bringing the total to **11** official backends (`agy`, `claude`, `codex`, `copilot`, `cursor`, `dsh`, `gemini`, `grok`, `kiro`, `opencode`, `qoder`). All use zero-dependency official non-interactive CLI protocols, fail-loud effort checks, and per-round isolation without modifying global CLI configs; the six new adapters are offline contract-tested:
  - `dsh` (DeepSeek Harness): `--profile headless --patch <round_dir/dsh_patch.json> --json --permission-mode workspace-write|read-only --approval-policy never -`, with fail-loud `off|low|high|max` effort validation.
  - `opencode`: `opencode run --format json` with piped stdin and per-round `OPENCODE_PERMISSION` environment isolation.
  - `gemini` (Google Gemini CLI): `gemini --output-format stream-json --approval-mode plan|auto_edit -p ""` with piped stdin.
  - `grok` (xAI Grok Build): `grok -p --prompt-file <round_dir/prompt.md> --output-format streaming-json --no-auto-update`, using `--sandbox read-only --permission-mode dontAsk` for read-only roles versus `acceptEdits` plus git-push denies for workers.
  - `cursor` (Cursor CLI): `cursor-agent` (with `agent` fallback) `-p --output-format stream-json`, restricting `--force` to the `worker` role.
  - `kiro` (AWS Kiro CLI): `kiro-cli chat --no-interactive --output-format stream-json`, using `--trust-tools read,grep,glob,fs_read` for read-only roles versus `--trust-all-tools` for workers, exact `--resume-id` session continuation, and fail-loud `low|medium|high|xhigh|max` effort validation.
- **Zero-dependency guardrailed Python workflow API (`relaypass/flow.py`)**: added `agent()` / `AgentSpec`, `flow()` / `FlowContext`, `StepResult`, `run()`, `parallel()` (mechanically requiring `worktree=True` when more than one writer shares a workspace), `synthesize()` (enforcing `readonly`), `cycle()`, `auto_revert_on_gate_fail`, `to_mermaid()`, and `summary()`.
- **CI size and architecture hygiene gate (`scripts/check_limits.py`)**: added a stdlib AST checker enforcing file/function line caps with ratcheted baselines and zero circular internal imports in CI, plus `ruff` development tooling configuration in `pyproject.toml`.
- **GitHub Releases workflow (`.github/workflows/release.yml`)**: added automated tag and `workflow_dispatch` releases with strict SemVer 2.0.0 validation, existing-tag SHA parity checks, tri-state `draft`/`prerelease` controls (`auto`/`true`/`false`), and a pre-release verification gate.

### Changed
- **Dynamic backend diagnostics**: `runner.py` errors and `cli.py` `--help` now derive backend names from `list_backends()` to prevent registry drift.

### Fixed
- **Adapter session safety and environment scrubbing (`relaypass/adapters/base.py` and all adapters)**: centralized `scrub_env`, `SAFE_SESSION_ID_RE`, `validate_session_id`, `resolve_resumable_sid`, and `is_real_number`; hardened git-push/global-option denies and multi-chunk stream assembly across `agy`, `claude`, `codex`, `copilot`, and `qoder`.
- **Core gates, trailers, snapshots, and staged revert (`core.py`, `policy.py`, `runner.py`)**: added contiguous terminal trailer parsing with conflicting-verdict fail-closed behavior, `--no-optional-locks` plus a 16 MiB stat fallback for fast snapshots, cumulative committed diffs (`base_head`) for `--allow-commit`/`--worktree`, atomic `export_worktree_patch`, index stage backup/restore in `revert`, a `shared_only` worktree `.git` drift check, blocked direct `review` after an ungated worker `error` (`last_error_phase`), and locked `sid` reload in `reply_job`.
- **Process lifecycle, PID reuse, cooperative cancellation, and config validation (`process.py`, `store.py`, `runner.py`, `config.py`, `cli.py`)**: added OS PID birth-time verification (`GetProcessTimes` / `/proc/<pid>/stat`) with stale-slot eviction, cooperative `.cancel` handling with threaded `_poll_communicate` (safe for >64 KiB POSIX stdin pipes), Windows `job.terminate()` plus `terminate_tree` defense-in-depth, locked `_save_round_job` preserving `--keep-worktree` metadata, `_reject_cancelling` on `reply`/`review`, strict TOML string-list/duplicate-alias validation, and `probe --binary` validation.

## [0.5.0] - 2026-12-07

### Added
- **Antigravity CLI (`agy`) backend adapter (`--backend agy`)**: added `relaypass/adapters/agy.py` and registered `agy` alphabetically in `REAL_BACKENDS`, CLI help, error prompts, package metadata, docs, and `skills/relaypass/SKILL.md`.
- **Headless `stream-json` transport & native resume**: drives `agy` (`1.5.25+`) via `--input-format stream-json --output-format stream-json` stdin NDJSON piping (omitting `-p`/`--print` and bypassing the Windows 32 KB command-line limit), with `--disable-slash-commands`, `--sandbox`, `--print-timeout <Ns>`, and `--conversation <conversation_id>` resume plus session-mismatch checks.
- **Model-neutral resolution & effort validation**: parses `agy models` TSV stdout (ignoring stderr progress text), fails closed with `agy_model_required` unless `--allow-opaque`, validates explicit `--effort` (`low|medium|high|xhigh|max`), and resolves concrete slugs, display labels, or `<base>-<effort>` pairs without hardcoded default models.
- **Per-round `--settings` isolation & env scrubbing**: writes session-scoped `round_dir/agy_settings.json` without modifying global `~/.gemini/antigravity-cli/settings.json` (`worker`: `--mode accept-edits` with workspace-only writes and MCP/URL/git-mutation denies; `reviewer` and `readonly`: official `default` mode `agentMode: ""` with `write_file(*)` and, for `readonly`, `command(*)` hard-denied), and strips inherited nested `ANTIGRAVITY_*` session variables while preserving proxy, CA certificate, and opt-in auth variables.
- **Fail-closed output parsing & offline/live verification**: parses both `--output-format json` and `stream-json` (`init`/`step_update`/`result`), excludes booleans from numeric metrics, fails closed on any non-`SUCCESS` status, `error`, or `finished_reason` (`print_timeout` classified as `agy_timeout`), gates timeout/error resumability on session initialization, and adds 78 offline unit/fake-CLI tests alongside live Windows end-to-end verification (`agy 1.5.25`).

## [0.4.1] - 2026-12-06

### Fixed
- **Reviewer `gate_failed` edit tracking**: `review_job` merges unauthorized reviewer-touched files into `job["touched_files"]` (filtered against `initial_snapshot`) and syncs `changes.patch`, so `revert` restores reviewer edits and subsequent `reply` rounds cannot launder them past the gate.
- **Reviewer config inheritance & locked resume updates**: `review_job` inherits persisted `reviewer_backend`, `reviewer_model`, `reviewer_effort` (when matching backend), and `binary` (when matching worker backend) from `job.json`; `cycle --resume-job` no longer lets global config defaults overwrite stored reviewer settings and wraps resume metadata updates in `store.hold_job`.
- **Qoder error diagnostics & resumability**: `QoderAdapter.parse_stream_json` extracts `result.errors` and `error_code`, excludes booleans from numeric checks, surfaces upstream `errors` when `stderr` is empty, and only marks failed sessions `resumable` when `init_count > 0` or `num_turns` is truthy.
- **Process cleanup, revert resilience & adapter escaping**: `run_cli` and `run_verify_commands` terminate child process trees on `BaseException`, `run_cli` preserves partial output on secondary timeout, `_sha256_file` hashes symlink targets without dereferencing, `revert_touched_files` converts per-file `OSError` to `skipped` (`revert_incomplete`, exit `5`) and unstages worker `git add` on pre-existing unstaged files, `JobStore` guards malformed `active.json` and cleans failed `.tmp` files, and `CodexAdapter.build_argv` JSON-encodes `model_reasoning_effort`.
- **Documentation**: documented `revert_incomplete` alongside `gate_failed` under exit code `5` in `README.md`, `README.zh-CN.md`, and `skills/relaypass/SKILL.md`, and noted the repo-local `.relaypass.toml` trust boundary (`--config` for untrusted repos).

## [0.4.0] - 2026-12-06

### Changed
- **Strict vendor and model neutrality (breaking)**: removed built-in `backend="qoder"` default (fail-closed `backend_required` when omitted/unconfigured), removed `QoderAdapter` `ROLE_DEFAULTS`, `MODEL_DEFAULT_EFFORT`, and `probe().recommended` (fail-closed `qoder_model_required` unless `--allow-opaque`), ordered real backends alphabetically (`claude`, `codex`, `copilot`, `qoder`), and removed vendor-specific pairing tables and prescribed review workflows from docs, `skills/relaypass/SKILL.md`, and diagrams.
- **Composable optional review**: added `cycle --review` / `--no-review` and `.relaypass.toml` `review = false` (persisted across `start` and `cycle --resume-job`) so worker/verify-only cycles can finish directly in `completed`.
- **Packaging & CI**: upgraded `pyproject.toml` to PEP 639 (`license = "MIT"`, dynamic version) and expanded GitHub Actions CI across `ubuntu-latest` and `windows-latest` with Python `3.11`, `3.12`, and `3.13` plus non-editable UTF-8 smoke tests.

### Added
- **Output-truncation & interrupted-round resilience**: classified `qodercli` `max_tokens`/`tool_use` conflicts as `qoder_output_truncated`, added optional `--max-output-tokens` and `--max-model-request-retries` passthrough, and preserved interrupted/timeout `native_session_id` and partial edits across all four real adapters.
- **Strict CLI & TOML contracts**: invalid CLI arguments exit `1` with JSON `invalid_args` (avoiding exit `2` `need_input` collisions), enforced CLI numeric bounds, added UTF-8 BOM stripping on `--brief-file`, fail-closed `RELAYPASS_CONFIG` when missing, and strict TOML scalar/section validation.

### Fixed
- **Cumulative multi-turn gate enforcement**: `reply_job` advances a per-clean-turn `gate_baseline` for non-file invariants (`HEAD`, git index flags, `.git/info/exclude`, `.git/config`, protected audit logs) while keeping file scope cumulative against `initial_snapshot` and blocking violation laundering after `gate_failed`/`error`; `review_job` rejects `gate_failed` jobs (`job_gate_failed`).
- **Git config & exclude tampering**: checks `.git/config` (and `config.worktree`) hashes alongside `.git/info/exclude`, `assume-unchanged`/`skip-worktree` flags, and ignored files matching `--deny`.
- **Safe Windows launcher**: `bin/relaypass.cmd` runs Python 3.11+ with `-P`, sets `NoDefaultCurrentDirectoryInExePath=1`, and avoids trailing-semicolon `PYTHONPATH` to prevent CWD executable and stdlib shadowing.
- **Safe revert & worktree patch hygiene**: `revert_job` rejects terminal jobs, reports `revert_incomplete` (exit `5`) on unrecovered non-file drift, enforces parent-directory symlink containment without following/overwriting symlinks, and cleans stale `changes.patch` when diffs return to empty.
- **Concurrency, cleanup & adapter isolation**: kernel-guarded lockfiles (`msvcrt`/`fcntl`), Win32 Job Object + POSIX process-group cleanup, 64-bit Windows `pid_alive` handles, slot-locked `run_cycle` transitions, disjoint-allow peer delta isolation, dynamic prompt fencing, template-echo verdict rejection, symlink-safe `git_diff_excerpt`, `--literal-pathspecs`, and `--setting-sources ""` / `--strict-mcp-config` on Claude Code.

## [0.3.0] - 2026-12-02

### Changed
- **Rebranded to `relaypass`**: unified CLI (`relaypass`), Python package (`relaypass`), Agent Skill (`skills/relaypass/SKILL.md`), and `RELAYPASS_*` environment variables under `YOIMIYA66/relaypass`.

### Added
- **Layered TOML profiles (`relaypass/config.py`)**: zero-dependency Python 3.11+ `tomllib` loader for `~/.config/relaypass/config.toml` and `<repo>/.relaypass.toml` with `--profile`, `--config`, `relaypass config show`, and unioned security-restrictive lists (`deny`, `audit_logs`).
- **Isolated worktree mode (`--worktree`)**: runs Worker, gates, and Reviewer inside a detached git worktree under `<state-dir>/worktrees/<job_id>`, leaves the main working tree untouched, exports `changes.patch`, enables overlapping parallel write jobs, and auto-cleans on `accept`/`cancel` (`--keep-worktree` to retain).
- **One-click safe rollback (`relaypass revert <job_id>`)**: restores only files touched by a job (restoring tracked files from `HEAD`, deleting job-created files, and restoring pre-existing dirty files from pre-job byte backups) or removes its isolated worktree without harming unrelated WIP.
- **Brand icon & workflow diagrams**: added vector icon (`docs/assets/icon.svg`) and Archify `3.3.4` dual-theme EN/ZH diagrams covering profiles, `--worktree`, and `revert`.

## [0.2.0] - 2026-12-02

### Added
- **Mechanical pre-review verification gate (`--enforce-verify`)**: runs `--verify-cmd` locally after file-scope gates, feeds failing output back into the same Worker session for auto-fix, or exits `6` (`verify_failed`) before invoking a reviewer.
- **Live `stderr` phase progress**: streams concise phase milestones to `stderr` while keeping `stdout` strict JSON (`-q` / `--quiet` to suppress).
- **Non-git fail-closed guard**: refuses silent no-op gating in non-git directories (`--allow-non-git` to opt out).
- **Workflow diagrams & CI**: added Archify-validated dual-theme diagrams and GitHub Actions v7 Ubuntu/Windows CI.

### Fixed
- **Staged changes in review diffs**: `git_diff_excerpt` runs `git diff HEAD -- <files>`.
- **Qoder `permission_denials` transparency**: surfaces `dont_ask` tool denials in round `warnings`.
- **Linux `.pyc` mtime flake**: stabilized `test_runner_and_cli.py` via `python -B`.

## 0.1.0 - 2026-12-02

### Added
- Initial release with official CLI adapters (`claude`, `codex`, `copilot`, `qoder`, `fake`), bidirectional multi-turn session resume, mechanical safety gates, bounded multi-open parallelism (`max_concurrent=4`), Windows `.cmd` launcher, and vendor-neutral Agent Skill.

[1.4.0]: https://github.com/YOIMIYA66/relaypass/compare/v1.3.0...v1.4.0
[1.3.0]: https://github.com/YOIMIYA66/relaypass/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/YOIMIYA66/relaypass/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/YOIMIYA66/relaypass/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.9.0...v1.0.0
[0.9.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/YOIMIYA66/relaypass/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/YOIMIYA66/relaypass/releases/tag/v0.2.0
