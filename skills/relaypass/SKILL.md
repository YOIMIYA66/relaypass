---
name: relaypass
description: Vendor-neutral delegation, bidirectional session handoff, mechanical safety gates, and guardrailed Python workflows across 11 official local headless CLI backends. Supports composable start/reply delegation, read-only exploration, optional independent review, cycle or cycle --no-review automation, native session resume, profiles, worktrees, parallel fan-out, read-only synthesis, and safe revert. Use for single-agent coding, parallel read-only audits, verify-only loops, or optional same-/cross-backend review.
---

# relaypass — Vendor-Neutral CLI Delegation & Mechanical Gates

Use `relaypass` with official local coding CLIs (`agy`, `claude`, `codex`, `copilot`, `cursor`, `dsh`, `gemini`, `grok`, `kiro`, `opencode`, `qoder`) from any host tool. It is standalone and workflow-agnostic: no vendor, model, effort tier, or review topology is preferred or required.

## Official Headless Backends

All adapters use official non-interactive protocols, scrub inherited session environment, and isolate each round without editing global CLI configuration.

| Backend | Headless Transport & Role Controls | Native Resume | `--effort` Behavior | Verification |
| :--- | :--- | :--- | :--- | :--- |
| `agy` | stdin `stream-json`; per-round `--settings`, `--sandbox`, and role write/command/MCP/URL/git policies | `--conversation` | `low`, `medium`, `high`, `xhigh`, `max`; validated | Verified end-to-end (`1.5.25`) |
| `claude` | `-p --output-format json`; worker `acceptEdits`, read-only `dontAsk`, role tools and denies | `--resume` | Pass through | **Offline contract-tested** |
| `codex` | `exec --json` with stdin; role `-s` / `sandbox_mode` | `exec resume` | Pass through as `model_reasoning_effort` | **Offline contract-tested** |
| `copilot` | `--output-format json --silent` with stdin; role tool/git controls | `--resume=` | Pass through as `--reasoning-effort` | Verified end-to-end (`1.0.124`; two-turn read-only `start` + `reply` + gate) |
| `cursor` | `cursor-agent` (`agent` fallback) `-p --output-format stream-json` with stdin; worker-only `--force` | `--resume` | Unsupported; fail loudly | **Offline contract-tested** |
| `dsh` | `--profile headless --json --approval-policy never -` with stdin and optional per-round `--patch`; role `--permission-mode` | `--session-id` | `off`, `low`, `high`, `max`; validated | **Offline contract-tested** |
| `gemini` | `--output-format stream-json -p ""` with stdin; worker `auto_edit`, read-only `plan` | `--resume` | Unsupported; fail loudly | **Offline contract-tested** |
| `grok` | `-p --prompt-file <round_dir/prompt.md> --output-format streaming-json --no-auto-update`; role sandbox/permission/git denies | `--resume` | Unsupported; fail loudly | **Offline contract-tested** |
| `kiro` | `kiro-cli chat --no-interactive --output-format stream-json` with stdin; role `--trust-all-tools` / `--trust-tools read,grep,glob,fs_read` | Exact `--resume-id` | `low`, `medium`, `high`, `xhigh`, `max`; validated | Verified end-to-end (`kiro-cli 3.7.1`; ACP `stream-json` + credits; two-turn read-only `start` + `reply` + gate) |
| `opencode` | `opencode run --format json` with stdin; per-round `OPENCODE_PERMISSION` | `--session` | Unsupported; fail loudly | **Offline contract-tested** |
| `qoder` | `qodercli --print --output-format stream-json`; role tools/denies and transcript verification | `--resume` | Pass through as `--reasoning-effort` | Verified end-to-end (`1.1.103`) |

Four official backends are verified end-to-end: `agy`, `copilot` (`1.0.124`), `kiro` (`kiro-cli 3.7.1`), and `qoder`. The other seven (`claude`, `codex`, `cursor`, `dsh`, `gemini`, `grok`, and `opencode`) are offline contract-tested and are not claimed as live E2E verified. The built-in `fake` backend is available for deterministic offline tests.

## Composable Operating Model

Choose only the primitives needed for the task:

1. **Direct delegation:** `start` / `reply` with mechanical allow, deny, audit-log, and git gates.
2. **Read-only exploration:** `start --role readonly` with edits forbidden mechanically.
3. **Verify-only automation:** `cycle --no-review --enforce-verify` runs worker, gates, local verification, and auto-fix without a reviewer.
4. **Optional independent review:** run `review` after `start`, or use `cycle` with any same- or cross-backend reviewer (supports blocking-only fix feedback, capability-gated warm Stage 2 re-review via `--resume-reviewer` / `--no-resume-reviewer` with incremental fix diffs and anti-goalpost-shifting rules, and 1-turn read-only trailer clarification).
5. **Guardrailed Python workflows:** use `relaypass.flow` (`agent`, `flow`, `parallel`, `synthesize`, `cycle`) for typed results and the same runner gates; multiple shared-workspace writers require `worktree=True`, synthesis is read-only, and `to_mermaid()` / `summary()` expose traces. Use `flow(..., flow_id=..., event_stream=...)` for atomic checkpoints and NDJSON events, then `flow(..., resume_from=<flow_id>, event_stream=...)` to resume completed stages.
6. **MCP, audit reports, declarative TOML DAGs, telemetry, JSON Schemas, validation, content gates, benchmarks, init, watch, completions & doctor --fix:** `relaypass mcp` serves 40 tools (including `relaypass_flow_run`, with optional `--tool-profile {full,hub-review}`), `resources/list` & `resources/read` & `resources/templates/list` (jobs, reports, and `relaypass://flow/<flow_id>`), `prompts/list` & `prompts/get` (3 workflow templates), and fine-grained `_meta.progressToken` `notifications/progress` over stdio JSON-RPC 2.0 or Streamable HTTP (`--transport http`) with Bearer auth and caller policy locks (`--allowed-roots`, `--require-worktree`, `--read-only`, `--disable-verify-cmds`); `relaypass start|cycle` supports `--max-files-changed`, `--max-diff-lines`, and `--block-secrets` content gates plus `--stream-events` NDJSON phase milestones (also persisted to `<job_dir>/events.jsonl`); `relaypass validate <FILE> [--strict]` runs schema + semantic preflight checks; `relaypass flows graph <FILE> [--format ascii|mermaid|json]` renders declarative flow DAGs; `relaypass stats` summarizes persisted jobs and flows (JSON/Markdown/CSV); `relaypass schema [config|flow|job] [--output DIR]` emits Draft 2020-12 JSON Schemas; `relaypass report <job_id> --format markdown|html|sarif` exports Markdown, offline HTML5, or SARIF 2.1.0 audit reports; `relaypass flows list|show|prune|run <file.toml>` manages checkpoints and declarative TOML DAGs; `relaypass bench` runs zero-credit local benchmarks; `relaypass init` scaffolds starter `.relaypass.toml` and MCP client configs; `relaypass watch [--job <job_id>]` monitors live slots, phase timelines, jobs, and flows; `relaypass completions bash|zsh|powershell` emits dynamic shell completions; `relaypass doctor --fix` safely repairs local state issues.
7. **Collaboration Hub, Workbench, Tunnels & Eval Export:** a shared local SQLite WAL Collaboration Hub (`relaypass hub` plus thread, message, decision, artifact, and review tools) links remote web and local agents on one `--state-dir`; the local Gate-First Workbench (`relaypass ui`) inspects gate evidence, diffs, inbox tickets, lineage, and telemetry; native `relaypass tunnel` (`init`, `supervise`, `status`, `restart`, `roots`, `add-root`, `remove-root`) plus `relaypass tunnel service-template` and `relaypass tunnel doctor` manage private bridges; and `relaypass eval export` writes privacy-sanitized failure cases for offline replay.

Every path preserves native session handoff where supported. Inspect the resulting diff/patch and desired checks, then `accept`, `revert`, or `cancel` as appropriate.

## Locating the CLI

Resolve `relaypass` from `PATH`, invoke `<relaypass-root>/bin/relaypass.cmd` (Windows), or run `python -m relaypass` (cross-platform); the module entry point accepts the same commands and arguments as the executable.

Before first use in a session, probe installed official CLIs:

```bash
relaypass probe
relaypass probe --no-cache
relaypass doctor --pretty
relaypass doctor --no-cache --cwd "<repo-path>" --backend copilot --backend kiro
```

Use `relaypass doctor` for one-shot runtime, Git/worktree, state-directory, and backend diagnostics. It returns one JSON report with recommendations; `--backend` is repeatable. Pass `--no-cache` to `probe` or `doctor` to bypass probe-cache reads/writes and probe live.

## Core Commands

### 1. Project Profiles (`.relaypass.toml`)

Save recurring repo defaults and named profiles in `<repo>/.relaypass.toml` (or `~/.config/relaypass/config.toml`), and inspect merged settings with:

```bash
relaypass config show --cwd "<repo-path>"
```

Security-restrictive lists (`deny`, `audit_logs`) union across global, repo, and CLI layers so narrow profiles never silently drop protections.

### 2. Optional Automated Cycle

Use `cycle` to compose Worker -> Mechanical Gate -> optional Verify Gate -> optional Independent Reviewer -> Auto-Fix without manual copy-paste:

```bash
relaypass cycle \
  --cwd "<repo-path>" \
  --backend claude --model "<model>" \
  --reviewer-backend codex --reviewer-model "<model>" \
  --allow "scripts/foo.py" --allow "tests/test_foo.py" \
  --deny "data/test/**" \
  --audit-log-unchanged "runs/test_access.log" \
  --verify-cmd "pytest -q --tb=line tests/test_foo.py" \
  --enforce-verify \
  --max-fix-rounds 1 \
  --max-credits 50 --max-cost-usd 5.00 \
  --brief-file "<path-to-brief.md>"
```

- Add `--no-review`, or set `review = false` in the selected profile, for worker/verify-only cycles that finish in `completed` without invoking a reviewer.
- Pass `--worktree` to run the selected cycle inside an isolated detached git worktree, leaving the main repo untouched and exporting `changes.patch`.
- `--max-credits <n>` and `--max-cost-usd <usd>` stop before extra review/fix rounds at either cumulative spend limit, returning `state="budget_exceeded"` and exit code `6`.
- Any same- or cross-backend pairing is supported; for example, `--backend copilot --model "<model>" --reviewer-backend qoder --reviewer-model "<model>"`.

### 3. Bidirectional Follow-Up (`NEED_INPUT`)

If `cycle` or `start` returns exit code `2` (`state: "need_input"`):

1. Read `last_round.parsed.question` (and `last_round.response_path` if needed).
2. Answer routine technical clarifications directly; escalate hard gates or user preferences to the user first.
3. Resume the **exact same native session** and continue the configured verification and optional review stages:

```bash
relaypass cycle --resume-job <job_id> --message "Use option B because ..."
```

For single-step back-and-forth without triggering review yet, use `relaypass reply <job_id> --message "..."`.

### 4. Read-Only Research, Safe Revert, and Acceptance

- Read-only parallel analysis (zero edits enforced mechanically):
  ```bash
  relaypass start --cwd "<repo-path>" --backend codex --role readonly --model "<model>" --brief "..."
  ```
- One-click safe rollback of ONLY files touched by a job (restores pre-existing dirty WIP from pre-job backups, removes worktree if `--worktree` was used, never touches unrelated files):
  ```bash
  relaypass revert <job_id> --reason "gate_failed cleanup"
  ```
- Inspect the actual diff/patch and desired verification results, then mark the job accepted (auto-cleans isolated worktree unless `--keep-worktree`):
  ```bash
  relaypass accept <job_id> --note "Inspected and accepted"
  ```
- Dry-run or land a job patch, and detect touched-file collisions across parallel worktrees before applying:
  ```bash
  relaypass apply <job_id> --check
  relaypass apply <job_id> --accept
  relaypass apply --check-overlaps <job1> <job2>
  ```
  `apply` always runs `git apply --check` before modifying target files; `--accept` also accepts the job and removes its worktree.
- Preview or apply fail-closed cleanup of inactive job state (defaults: keep 20 newest and prune eligible jobs older than 7 days):
  ```bash
  relaypass prune --dry-run
  relaypass prune --keep-last 50 --older-than-days 30
  ```
  The retention filters are independent and combine by union; active slots, live worktrees, running/cancelling jobs, recent unreadable directories, and symlinks are protected.

## Exit Codes & Next Actions

| Exit | State | Next Action |
| :--- | :--- | :--- |
| `0` | `ready_for_final_review` | Read `last_review.report_path`, inspect real `git diff` (or `patch_path`) and key checks, then run `accept` or continue as needed. |
| `0` | `completed` / `awaiting_review` / `accepted` / `cancelled` / `reverted` | Read `last_round.response_path`; optionally run `review`, inspect, or accept. |
| `2` | `need_input` | Answer question via `cycle --resume-job <id> --message ...` (or ask user if major decision). |
| `3` | `blocked` | **Hard gate reached.** Stop immediately, report `last_round.parsed.reason` to the user, and wait for human sign-off. |
| `4` | `review_failed` | Auto-fix budget exhausted; inspect `last_review.report_path` and guide Worker or fix directly. |
| `5` | `gate_failed` / `revert_incomplete` | Mechanical violation (`last_round.gate.violations`: out-of-scope edit, forbidden path, unauthorized commit, audit-log tamper, non-git dir, or reviewer edit) — run `relaypass revert <job_id>`; or incomplete `revert` (`revert.skipped` lists items requiring manual cleanup). |
| `6` | `verify_failed` / `budget_exceeded` | Verification failed after auto-fix budget (inspect `last_verify`), or `--max-credits` / `--max-cost-usd` stopped further review/fix rounds at the configured spend limit. |
| `1` | `error` | Runtime/CLI/config/concurrency error; read `error.code` and `error.message`. Invalid CLI arguments also exit `1` with JSON `error.code == "invalid_args"` (never collides with exit code `2` `need_input`). |

## Concurrency Rules (Bounded Parallelism)

- Default limit is `--max-concurrent 4` active delegated jobs (dead PIDs auto-evicted).
- Multiple `readonly` or `reviewer` jobs run concurrently on the same repository.
- Multiple `worker` jobs run concurrently on the same repository when their `--allow` globs are disjoint, **or** when using `--worktree` (automatic isolated worktrees). Overlapping in-place write scopes are rejected mechanically (`write_overlap`).

## Non-Negotiable Safety Invariants

1. **Official CLIs only**: Never bypass auth, extract tokens, or route through reverse proxies.
2. **Commit safety is configurable:** `forbid_commit=True` is the safe default; opt in with `--allow-commit` only when the selected workflow permits worker commits.
3. **Never weaken mechanical gates**: Always pass `--allow` globs for write jobs, `--deny` for protected paths, and `--audit-log-unchanged` for access logs (or configure them in `.relaypass.toml`).
4. **Never bypass hard gates**: On `BLOCKED` or any project hard gate, stop and escalate to the user.
5. **Inspect before acceptance:** Review the actual diff/patch and relevant verification outputs before `accept`; independent model review remains optional.
