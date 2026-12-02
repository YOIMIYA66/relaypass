---
name: agent-relay
description: Delegate scoped implementation, analysis, or read-only review work to external official CLI agents (Qoder CLI, Codex CLI, Claude Code, GitHub Copilot CLI) with bidirectional multi-turn session resume, mechanical scope/no-commit gates, and automated Worker -> Independent Reviewer -> Coordinator 2nd Review cycles. Use when dispatching coding or review tasks to another local CLI agent or running a cross-model review loop.
---

# agent-relay — Multi-Agent CLI Delegation & Review Relay

Use `agent-relay` to delegate scoped work from a **Coordinator** agent (e.g., Antigravity Gemini, Claude, Codex) to local official CLI backends (`qoder`, `codex`, `claude`, `copilot`) with zero reverse proxies, strict mechanical safety gates, and true bidirectional multi-turn session continuity.

## Operating Model

```
Coordinator (plans, scopes, holds sole git commit authority)
  -> agent-relay cycle
       1. Worker (official CLI, allowlisted paths, no git commit)
       2. Mechanical Gate (allow/deny globs, HEAD unchanged, audit logs unchanged)
       3. Independent Reviewer (fresh zero-context read-only session, zero-diff gate)
       4. Auto-fix loop (on Reviewer FAIL, resumes Worker's exact native session, then re-reviews)
  -> Coordinator 2nd Review (inspect actual git diff + run key checks + commit/accept)
```

## Locating the CLI

Resolve `agent-relay` from PATH, or invoke `<relay-root>/bin/agent-relay.cmd` (Windows) / `python -X utf8 -m agent_relay.cli` (cross-platform).

Before first use in a session, probe available official CLIs:

```bash
agent-relay probe
```

## Recommended Credit-Balanced Pairings (Qoder Backend)

When using `--backend qoder`, prefer explicit, community-vetted concrete models and cross-family pairing between Worker and Reviewer:

| Role | Default Model | Effort | Why |
| :--- | :--- | :--- | :--- |
| Worker (code edits + tests) | `GLM-5.4` or `DeepSeek-Flash` | `high` | Strong multi-turn coding with lower per-turn credit burn |
| Independent Reviewer (read-only) | `Kimi-K3.1-Pro` | `high` | High-intelligence audit on shorter review turns; different model family from Worker |
| Fallback | `Qwen4-Max` | `xhigh` | Alternate concrete model if primary hits limits |

Opaque tiers (`Auto`, `Ultimate`, `Fast`, `Efficient`, `Sonus`, `Cantus`) are refused by default unless `--allow-opaque` is explicitly requested by the user.

## Core Commands

### 1. Automated End-to-End Cycle (Default)

Prefer `cycle` so Worker -> Mechanical Gate -> Independent Reviewer -> Auto-Fix runs without manual copy-paste:

```bash
agent-relay cycle \
  --cwd "<repo-path>" \
  --backend qoder --model GLM-5.4 --effort high \
  --reviewer-backend qoder --reviewer-model Kimi-K3.1-Pro --reviewer-effort high \
  --allow "scripts/foo.py" --allow "tests/test_foo.py" \
  --deny "data/test/**" \
  --audit-log-unchanged "runs/test_access.log" \
  --verify-cmd "pytest -q --tb=line tests/test_foo.py" \
  --enforce-verify \
  --max-fix-rounds 1 \
  --brief-file "<path-to-brief.md>"
```

Cross-backend pairing works identically (e.g., `--backend qoder --model DeepSeek-Flash --reviewer-backend codex`).

### 2. Bidirectional Follow-Up (`NEED_INPUT`)

If `cycle` or `start` returns exit code `2` (`state: "need_input"`):

1. Read `last_round.parsed.question` (and `last_round.response_path` if more context is needed).
2. If the question is routine technical clarification within your authority, answer it directly. If it crosses a hard gate or user preference, ask the user first.
3. Resume the **exact same native session** and automatically continue into independent review:

```bash
agent-relay cycle --resume-job <job_id> --message "Use option B because ..."
```

For single-step conversational back-and-forth without triggering review yet, use `reply`:

```bash
agent-relay reply <job_id> --message "Clarification: ..."
```

### 3. Manual Stepwise Control & Read-Only Research

- Read-only analysis (zero edits enforced mechanically):
  ```bash
  agent-relay start --cwd "<repo-path>" --backend qoder --role readonly --model DeepSeek-Flash --brief "..."
  ```
- Standalone independent review on an existing job:
  ```bash
  agent-relay review <job_id> --backend qoder --model Kimi-K3.1-Pro
  ```
- Inspect job status / active slots:
  ```bash
  agent-relay status <job_id>
  agent-relay jobs
  ```
- Mark job accepted after your 2nd review and local commit:
  ```bash
  agent-relay accept <job_id> --note "2nd review PASS; committed as <sha>"
  ```

## Exit Codes & Coordinator Actions

| Exit | State | Coordinator Action |
| :--- | :--- | :--- |
| `0` | `ready_for_final_review` | Read `last_review.report_path`, inspect real `git diff`, run focused verification, then commit and run `accept`. |
| `0` | `completed` / `awaiting_review` | Read `last_round.response_path` and proceed. |
| `2` | `need_input` | Answer question via `cycle --resume-job <id> --message ...` (or ask user if major decision). |
| `3` | `blocked` | **Hard gate reached.** Stop immediately, report `last_round.parsed.reason` to the user, and wait for human sign-off. |
| `4` | `review_failed` | Auto-fix budget exhausted; read `last_review.report_path`, diagnose root cause, and decide whether to guide Worker (`cycle --resume-job`) or fix directly. |
| `5` | `gate_failed` | Mechanical violation (`last_round.gate.violations`: out-of-scope edit, forbidden path, unauthorized commit, audit-log tamper, non-git dir, or reviewer edit). Inspect `git status`/`git diff` immediately and revert unauthorized changes before continuing. |
| `6` | `verify_failed` | Local `--enforce-verify` command(s) failed after auto-fix budget; independent reviewer was skipped to save credits. Inspect `last_verify` and decide whether to guide Worker (`cycle --resume-job`) or fix directly. |
| `1` | `error` | Runtime/CLI/concurrency error; read `error.code` and `error.message`. |

## Concurrency Rules (Bounded Parallelism)

- Default limit is `--max-concurrent 4` active delegated jobs (dead PIDs are evicted automatically).
- Multiple `readonly` or `reviewer` jobs may run concurrently on the same repository.
- Multiple `worker` jobs may run concurrently on the same repository **only when their `--allow` globs are disjoint**, or when each worker runs in a separate `git worktree`. Overlapping write scopes are rejected mechanically (`write_overlap`).

## Non-Negotiable Safety Invariants

1. **Official CLIs only**: Never bypass auth, extract tokens, or route through reverse proxies.
2. **Never delegate `git commit` or `git push`**: Keep default `forbid_commit=True`; only the Coordinator commits after 2nd review, and never push unless explicitly authorized.
3. **Never weaken mechanical gates**: Always pass `--allow` globs for write jobs, `--deny` for protected paths (e.g. sealed test data), and `--audit-log-unchanged` for access logs.
4. **Never bypass hard gates**: On `BLOCKED` or any project hard gate (frozen test data, spending/billing, schema/label changes, destructive ops), stop and escalate to the user.
5. **Independent 2nd review**: Never rubber-stamp a `ready_for_final_review` result without inspecting the actual working-tree diff and key verification outputs yourself.
