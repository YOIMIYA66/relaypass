<div align="center">

<img src="docs/assets/icon.svg" alt="agent-relay icon" width="96" height="96">

# agent-relay

**Vendor-neutral, Windows-native & cross-platform multi-agent CLI delegation and bidirectional review relay.**

Orchestrate your local official coding CLIs (`qodercli`, `codex`, `claude`, `copilot`) with **zero reverse proxies**, **native multi-turn session resume**, **mechanical safety gates**, and an **automated Worker → Independent Reviewer → Coordinator 2nd Review** loop.

<p>
  <a href="https://github.com/YOIMIYA66/agent-relay/actions/workflows/ci.yml">
    <img src="https://github.com/YOIMIYA66/agent-relay/actions/workflows/ci.yml/badge.svg" alt="CI">
  </a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib)-2ea44f" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-0078D4" alt="Platforms">
  <a href="LICENSE">
    <img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License">
  </a>
</p>

**English** · [简体中文](README.zh-CN.md) · [Changelog](CHANGELOG.md) · [Acceptance Benchmarks](ACCEPTANCE.md) · [Agent Skill](skills/agent-relay/SKILL.md) · [Rollback](ROLLBACK.md)

</div>

---

## Why `agent-relay`?

When using multiple coding agents (e.g. Antigravity Gemini as Coordinator, Qoder CLI / Codex / Claude Code as Workers and Independent Reviewers), manual copy-paste breaks flow—while unofficial reverse proxies risk account suspension. `agent-relay` gives you a clean, auditable local bridge:

- **Official CLIs Only (Lowest Account Risk)** — Invokes your installed native CLIs (`qodercli`, `codex`, `claude`, `copilot`) via existing official logins. Zero reverse proxies, zero token scraping, zero API spoofing.
- **True Bidirectional Multi-Turn Conversations** — Delegated agents can pause with `NEED_INPUT` and ask clarifying questions; `reply` or `cycle --resume-job` resumes the **exact native backend session** (`--resume` / `codex exec resume`) instead of starting over.
- **Automated Dual-Review Loop (`cycle`)** — Runs `Worker → Mechanical Gate → Fresh Zero-Context Reviewer → Auto-Fix (same Worker session) → Ready for Coordinator 2nd Review` in one command.
- **Mechanical Safety Gates (Never Trust Prompts Alone)** — Enforces `--allow` edit whitelists, `--deny` forbidden paths, `HEAD` unchanged (`forbid_commit` by default), `--audit-log-unchanged` SHA-256 invariance, and **fail-closed zero-diff verification** on read-only reviewers.
- **Bounded Multi-Open Parallelism** — Runs up to `--max-concurrent 4` delegated jobs safely on Windows and POSIX (zero `fcntl`): parallel read-only/review jobs run freely, parallel write jobs require disjoint `--allow` globs or separate `git worktree`s, and dead PIDs are auto-evicted.
- **Zero Runtime Dependencies** — Pure Python 3.11+ standard library, with a native Windows `.cmd` launcher and a vendor-neutral `SKILL.md`.

---

## How It Works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-light.svg">
    <img alt="agent-relay Dual-Review Delegation Workflow" src="docs/assets/workflow-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <sub>Source-backed workflow diagram generated & validated with <a href="https://github.com/tt-a1i/archify">Archify</a> · <a href="docs/assets/workflow.html">Standalone interactive HTML</a></sub>
</p>

---

## Installation

### Option 1: Editable Python Install (Windows / macOS / Linux)

```bash
git clone https://github.com/YOIMIYA66/agent-relay.git
cd agent-relay
pip install -e .
agent-relay --version
```

### Option 2: Direct Windows Launcher (Zero `pip` Needed)

Add `<clone-dir>\bin` to your User `PATH` and call `agent-relay` directly (powered by `bin\agent-relay.cmd`; set `AGENT_RELAY_PYTHON` to pin a specific Python 3.11+ interpreter).

### Register the Agent Skill

`skills/agent-relay/SKILL.md` is vendor-neutral and works with Antigravity, Claude Code, Codex CLI, Copilot CLI, Qoder CLI, or skill managers such as Magpie:

```bash
# Standard shared skills directory
mkdir -p ~/.agents/skills/agent-relay
cp skills/agent-relay/SKILL.md ~/.agents/skills/agent-relay/SKILL.md
```

---

## Quickstart

### 1. Probe Installed Official CLIs

```bash
agent-relay probe
```

Returns compact JSON with binary paths, versions, resume support, and (for Qoder) verified flags and account-available models.

### 2. Run an End-to-End Dual-Review Cycle

```powershell
agent-relay cycle `
  --cwd "path\to\repo" `
  --backend qoder --model GLM-5.4 --effort high `
  --reviewer-backend qoder --reviewer-model Kimi-K3.1-Pro --reviewer-effort high `
  --allow "src/module.py" --allow "tests/test_module.py" `
  --deny "data/sealed/**" `
  --audit-log-unchanged "runs/test_access.log" `
  --verify-cmd "python -m pytest -q tests/test_module.py" `
  --enforce-verify `
  --max-fix-rounds 1 `
  --brief "Fix edge case X in src/module.py and add a regression test."
```

> **Tip**: `--enforce-verify` runs `--verify-cmd` locally right after the Worker finishes—if tests fail, the exact error output is fed straight back into the same Worker session (or exits `6`) **before** spending Independent Reviewer credits. Live phase milestones stream to `stderr` while `stdout` stays strict JSON (pass `-q` / `--quiet` to silence `stderr`).
>
> **Cross-provider pairing** works out of the box—for example `--backend qoder --model DeepSeek-Flash --reviewer-backend codex` or `--backend codex --reviewer-backend claude`.

### 3. Bidirectional Follow-Up (`NEED_INPUT`)

If the worker pauses with exit code `2` (`state: "need_input"`), answer its question in the **exact same native session** and automatically continue into independent review:

```bash
agent-relay cycle --resume-job <job_id> --message "Use strategy B and keep the public signature unchanged."
```

For single-turn conversational back-and-forth without triggering review yet, use `agent-relay reply <job_id> --message "..."`.

### 4. Coordinator 2nd Review & Accept

When `cycle` exits `0` with `"ready_for_final_review": true`:

1. Read `last_review.report_path`
2. Inspect the real working-tree `git diff` and run key checks
3. Commit locally (only the Coordinator holds `git commit` authority)
4. Close the job:

```bash
agent-relay accept <job_id> --note "2nd review PASS; committed as <sha>"
```

---

## Supported Backends

| Backend | Official CLI | Native Session Resume | Read-Only Isolation | Live Status |
| :--- | :--- | :--- | :--- | :--- |
| `qoder` | `qodercli` (`1.1.103+`) | `--resume <uuid>` | `--tools` + `--disallowed-tools Edit,Write,mcp_call,mcp_get,mcp_list` + native transcript cross-check | Verified end-to-end |
| `codex` | `codex` | `codex exec resume <thread_id>` | `-s read-only` / `-c sandbox_mode="read-only"` | Probed + unit-tested |
| `claude` | `claude` | `--resume <session_id>` | `--permission-mode dontAsk` + `--disallowed-tools Edit,Write` | Probed + unit-tested |
| `copilot` | `copilot` | `--resume=<session_id>` | `--deny-tool write` + stdin piping | Probed + unit-tested |
| `fake` | Built-in test stub | Deterministic scripted turns | Full offline CLI & gate testing | Verified in CI |

### Recommended Credit-Balanced Qoder Pairing

To balance intelligence, cross-family review diversity, and credit burn on `qodercli 1.1.103`:

| Role | Default Model | Effort | Real Observed Credits ([ACCEPTANCE.md](ACCEPTANCE.md)) |
| :--- | :--- | :--- | :--- |
| **Worker** (multi-step edits & tests) | `GLM-5.4` or `DeepSeek-Flash` | `high` | `1.68` (small bugfix) · `74.72` (multi-file doc + build audit) |
| **Independent Reviewer** (zero-context audit) | `Kimi-K3.1-Pro` | `high` | `1.63` (small PR) · `22.83` (multi-file audit, caught 2 P2 issues) |
| **Read-only / Q&A** | `DeepSeek-Flash` | `high` | `0.05 – 0.11` per turn |
| **Fallback** | `Qwen4-Max` | `xhigh` | Alternate concrete model if primary hits limits |

Opaque black-box tiers (`Auto`, `Ultimate`, `Fast`, `Efficient`, `Sonus`, `Cantus`) are **blocked pre-flight** (`qoder_opaque_model`, `0` credits spent) unless `--allow-opaque` is explicitly passed.

---

## Mechanical Safety Gates & Exit Codes

Every round captures a pre/post workspace snapshot (per-file SHA-256 of pre-existing dirty/untracked files so unrelated work-in-progress is cleanly ignored, while untracked `__pycache__`/`.pytest_cache` bytecode noise is filtered):

| Protection | How It Is Enforced |
| :--- | :--- |
| **Scope allowlist** (`--allow`) | Rejects edits outside allowed globs (works even when the repo already has unrelated dirty files) |
| **Forbidden paths** (`--deny`) | Always wins over `--allow` (e.g., protect sealed test splits or secrets) |
| **No unauthorized commits** | Verifies `git HEAD` is unchanged unless `--allow-commit` is passed |
| **Non-git fail-closed** | Refuses silent no-op gating in non-git folders when `--allow`/`--deny`/read-only is used (`--allow-non-git` to opt out) |
| **Pre-review verify gate** (`--enforce-verify`) | Runs `--verify-cmd` locally before invoking Reviewer; auto-fixes in the same Worker session or exits `6` |
| **Audit-log integrity** (`--audit-log-unchanged`) | Verifies exact SHA-256 invariance of protected log files |
| **Fail-closed reviewer** | Fails if a read-only reviewer modifies any file **or** omits an explicit `REVIEW_VERDICT` trailer |
| **Bounded parallelism** (`--max-concurrent 4`) | Allows concurrent read-only/review jobs and disjoint-allowlist (or worktree) write jobs; blocks overlapping writes (`write_overlap`) and auto-evicts dead PIDs |

| Exit Code | State | Meaning & Coordinator Action |
| :---: | :--- | :--- |
| `0` | `ready_for_final_review` / `completed` / `awaiting_review` / `accepted` | Ready for next phase or Coordinator 2nd review & commit |
| `1` | `error` | Runtime, validation, adapter, or concurrency error (`RelayError`) |
| `2` | `need_input` | Agent asked a question — call `cycle --resume-job <id> --message "..."` |
| `3` | `blocked` | Hard gate encountered — **stop and escalate to the human user** |
| `4` | `review_failed` | Independent reviewer returned `FAIL` after auto-fix budget exhausted |
| `5` | `gate_failed` | Mechanical safety gate violated — inspect `git status`/`git diff` and revert unauthorized changes |
| `6` | `verify_failed` | Local `--enforce-verify` command(s) failed after auto-fix budget; reviewer skipped to save credits |

---

## Architecture

```text
agent-relay/
├── agent_relay/
│   ├── core.py          # Data models, prompt wrappers, fail-closed trailer parser
│   ├── process.py       # Cross-platform subprocess runner, PID liveness, atomic lockfile (zero fcntl)
│   ├── policy.py        # Git SHA-256 snapshot/delta, glob overlap check, mechanical gate, diff excerpt
│   ├── store.py         # Atomic job JSON store + bounded multi-open active slot registry
│   ├── runner.py        # start / reply / review / cycle / accept / cancel orchestration
│   ├── cli.py           # Argparse CLI + semantic exit codes
│   └── adapters/        # Provider-isolated CLI adapters (qoder, codex, claude, copilot, fake)
├── bin/
│   └── agent-relay.cmd  # Zero-install Windows launcher
├── skills/
│   └── agent-relay/SKILL.md  # Vendor-neutral Agent Skill
├── tests/               # Offline unit & CLI integration suite (Ubuntu + Windows CI)
├── ACCEPTANCE.md        # Empirical sandbox & production trial report
└── ROLLBACK.md          # Clean uninstall & host-config restoration guide
```

Runtime job logs and round artifacts live outside target repositories under `state/` (gitignored) or `$AGENT_RELAY_STATE_DIR` / `--state-dir`.

---

## Roadmap

- [x] **Mechanical pre-review verification gate** (`--enforce-verify`, exit `6` on `verify_failed`) — shipped in `v0.2.0`
- [x] **Staged diff (`git diff HEAD`) + non-git fail-closed gate hardening** — shipped in `v0.2.0`
- [x] **Live `stderr` phase progress** (`--quiet` to suppress, `stdout` stays strict JSON) — shipped in `v0.2.0`
- [ ] **Project profiles (`.agent-relay.toml`)**: save per-repo defaults (`backend`, `model`, `deny`, `audit_logs`) to replace long CLI invocations
- [ ] **Live end-to-end verification** for `codex`, `claude`, and `copilot` adapters + optional `--worktree` and `revert` commands

---

## Dev Profile

- `quick-test`: `python -X utf8 -m pytest -q --tb=line tests/test_core_and_policy.py tests/test_store_and_locks.py`
- `full-test`: `python -X utf8 -m pytest -q --tb=line`
- `high-risk`: `agent_relay/policy.py` (mechanical gates), `agent_relay/store.py` (locking & write-overlap guard), `agent_relay/adapters/qoder.py` (tool denial & transcript verification), `agent_relay/process.py` (Windows PID & process-tree cleanup)
- `do-not-edit`: `LICENSE`, active runtime `state/` files while jobs are running

---

## License & Attribution

Released under the [MIT License](LICENSE).

`qodercli 1.1.103` stream-json schema, built-in `mcp_call` / `mcp_get` / `mcp_list` proxy denial, and native transcript verification findings were informed by MIT-licensed research in [rullerzhou-afk/codex-cli-delegate](https://github.com/rullerzhou-afk/codex-cli-delegate), rewritten from scratch as a cross-platform Windows + POSIX package with multi-backend bidirectional orchestration and mechanical safety gates.
