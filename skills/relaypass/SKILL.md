---
name: relaypass
description: Multi-agent CLI collaboration, bidirectional handoff, and mechanical safety gate relay for official local CLI agents (Qoder CLI, Codex CLI, Claude Code, GitHub Copilot CLI). Supports native multi-turn session resume, .relaypass.toml profiles, isolated --worktree execution, one-click safe revert, and automated Worker -> Mechanical Gate -> Verify Gate -> Independent Reviewer -> Coordinator 2nd Review cycles. Use when orchestrating multi-agent coding, parallel read-only audits, or cross-model review loops.
---

# relaypass — Multi-Agent CLI Collaboration & Gate Relay

Use `relaypass` to coordinate **multi-agent collaboration** across official local coding CLIs (`qoder`, `codex`, `claude`, `copilot`) from any host Coordinator (Antigravity, Claude Code, Codex, Copilot) with zero reverse proxies, strict mechanical safety gates, and true bidirectional multi-turn session resume.

## Multi-Agent Operating Model

```
Coordinator (plans, scopes, holds sole git commit authority)
  -> relaypass cycle [--profile <name>] [--worktree] [--enforce-verify]
       1. Worker CLI (official login, allowlisted paths, no git commit)
       2. Mechanical File/Git Gate (--allow, --deny, HEAD unchanged, audit logs unchanged)
       3. Local Verify Gate (optional --enforce-verify before spending reviewer credits)
       4. Independent Reviewer (fresh zero-context read-only session, zero-diff gate)
       5. Auto-fix loop (on verify/review FAIL, resumes Worker's exact native session)
  -> Coordinator 2nd Review (inspect real diff/patch + key checks + commit & accept, or revert)
```

## Locating the CLI

Resolve `relaypass` from `PATH`, or invoke `<relaypass-root>/bin/relaypass.cmd` (Windows) / `python -X utf8 -m relaypass.cli` (cross-platform).

Before first use in a session, probe installed official CLIs:

```bash
relaypass probe
```

## Recommended Credit-Balanced Pairings (Qoder Backend)

When using `--backend qoder`, prefer explicit, community-vetted concrete models and cross-family pairing between Worker and Independent Reviewer:

| Role | Default Model | Effort | Why |
| :--- | :--- | :--- | :--- |
| Worker (code edits + tests) | `GLM-5.4` or `DeepSeek-Flash` | `high` | Strong multi-turn coding with lower per-turn credit burn |
| Independent Reviewer (read-only) | `Kimi-K3.1-Pro` | `high` | High-intelligence audit on shorter review turns; different model family from Worker |
| Fallback | `Qwen4-Max` | `xhigh` | Alternate concrete model if primary hits limits |

Opaque tiers (`Auto`, `Ultimate`, `Fast`, `Efficient`, `Sonus`, `Cantus`) are refused by default unless `--allow-opaque` is explicitly requested by the user.

## Core Commands

### 1. Project Profiles (`.relaypass.toml`)

Save recurring repo defaults and named profiles in `<repo>/.relaypass.toml` (or `~/.config/relaypass/config.toml`), and inspect merged settings with:

```bash
relaypass config show --cwd "<repo-path>"
```

Security-restrictive lists (`deny`, `audit_logs`) union across global, repo, and CLI layers so narrow profiles never silently drop protections.

### 2. Automated Multi-Agent Cycle (Default)

Prefer `cycle` so Worker -> Mechanical Gate -> Verify Gate -> Independent Reviewer -> Auto-Fix runs without manual copy-paste:

```bash
relaypass cycle \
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

- Pass `--worktree` to run the entire cycle inside an isolated detached git worktree (leaving the main repo working tree untouched, exporting `changes.patch`, and allowing concurrent overlapping write jobs on the same repository).
- Cross-backend pairing works identically (e.g. `--backend qoder --model DeepSeek-Flash --reviewer-backend codex`).

### 3. Bidirectional Follow-Up (`NEED_INPUT`)

If `cycle` or `start` returns exit code `2` (`state: "need_input"`):

1. Read `last_round.parsed.question` (and `last_round.response_path` if needed).
2. Answer routine technical clarifications directly; escalate hard gates or user preferences to the user first.
3. Resume the **exact same native session** and automatically continue into verification & independent review:

```bash
relaypass cycle --resume-job <job_id> --message "Use option B because ..."
```

For single-step back-and-forth without triggering review yet, use `relaypass reply <job_id> --message "..."`.

### 4. Read-Only Research, Safe Revert, and Acceptance

- Read-only parallel analysis (zero edits enforced mechanically):
  ```bash
  relaypass start --cwd "<repo-path>" --backend qoder --role readonly --model DeepSeek-Flash --brief "..."
  ```
- One-click safe rollback of ONLY files touched by a job (restores pre-existing dirty WIP from pre-job backups, removes worktree if `--worktree` was used, never touches unrelated files):
  ```bash
  relaypass revert <job_id> --reason "gate_failed cleanup"
  ```
- Mark job accepted after Coordinator 2nd review & local commit (auto-cleans isolated worktree unless `--keep-worktree`):
  ```bash
  relaypass accept <job_id> --note "2nd review PASS; committed as <sha>"
  ```

## Exit Codes & Coordinator Actions

| Exit | State | Coordinator Action |
| :--- | :--- | :--- |
| `0` | `ready_for_final_review` | Read `last_review.report_path`, inspect real `git diff` (or `patch_path`), verify key checks, commit, then run `accept`. |
| `0` | `completed` / `awaiting_review` / `accepted` / `cancelled` / `reverted` | Read `last_round.response_path` and proceed. |
| `2` | `need_input` | Answer question via `cycle --resume-job <id> --message ...` (or ask user if major decision). |
| `3` | `blocked` | **Hard gate reached.** Stop immediately, report `last_round.parsed.reason` to the user, and wait for human sign-off. |
| `4` | `review_failed` | Auto-fix budget exhausted; inspect `last_review.report_path` and guide Worker or fix directly. |
| `5` | `gate_failed` | Mechanical violation (`last_round.gate.violations`: out-of-scope edit, forbidden path, unauthorized commit, audit-log tamper, non-git dir, or reviewer edit). Run `relaypass revert <job_id>` to cleanly undo worker changes before retrying. |
| `6` | `verify_failed` | Local `--enforce-verify` command(s) failed after auto-fix budget; independent reviewer skipped to save credits. Inspect `last_verify`. |
| `1` | `error` | Runtime/CLI/config/concurrency error; read `error.code` and `error.message`. Invalid CLI arguments also exit `1` with JSON `error.code == "invalid_args"` (never collides with exit code `2` `need_input`). |

## Concurrency Rules (Bounded Parallelism)

- Default limit is `--max-concurrent 4` active delegated jobs (dead PIDs auto-evicted).
- Multiple `readonly` or `reviewer` jobs run concurrently on the same repository.
- Multiple `worker` jobs run concurrently on the same repository when their `--allow` globs are disjoint, **or** when using `--worktree` (automatic isolated worktrees). Overlapping in-place write scopes are rejected mechanically (`write_overlap`).

## Non-Negotiable Safety Invariants

1. **Official CLIs only**: Never bypass auth, extract tokens, or route through reverse proxies.
2. **Never delegate `git commit` or `git push`**: Keep default `forbid_commit=True`; only the Coordinator commits after 2nd review.
3. **Never weaken mechanical gates**: Always pass `--allow` globs for write jobs, `--deny` for protected paths, and `--audit-log-unchanged` for access logs (or configure them in `.relaypass.toml`).
4. **Never bypass hard gates**: On `BLOCKED` or any project hard gate, stop and escalate to the user.
5. **Independent 2nd review**: Never rubber-stamp `ready_for_final_review` without inspecting the actual diff/patch and verification outputs yourself.
