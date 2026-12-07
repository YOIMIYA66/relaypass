<div align="center">

<img src="docs/assets/icon.svg" alt="relaypass icon" width="80" height="80">

# relaypass

**Vendor-Neutral Multi-CLI Delegation, Bidirectional Handoff & Mechanical Safety Gates.**

Use your local official coding agents (`agy`, `claude`, `codex`, `copilot`, `qoder`) through composable primitives—with **zero reverse proxies**, **native multi-turn session resume**, **`.relaypass.toml` profiles**, **isolated `--worktree` execution**, **one-click safe `revert`**, optional verification, and optional independent review.

<p>
  <a href="https://github.com/YOIMIYA66/relaypass/actions/workflows/ci.yml"><img src="https://github.com/YOIMIYA66/relaypass/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/dependencies-zero%20(stdlib)-2ea44f" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-0078D4" alt="Platforms">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"></a>
</p>

**English** · [简体中文](README.zh-CN.md) · [Changelog](CHANGELOG.md) · [Acceptance Benchmarks](ACCEPTANCE.md) · [Agent Skill](skills/relaypass/SKILL.md) · [Rollback](ROLLBACK.md)

</div>

---

## Why `relaypass`?

`relaypass` is a standalone delegation and safety-gate tool for installed official CLIs. Delegate to one agent, run read-only exploration, add local verification, or compose same- or cross-backend review—without a prescribed host agent, model family, or workflow:

- **Official CLIs Only** — Invokes native local CLIs (`agy`, `claude`, `codex`, `copilot`, `qodercli`) via existing official logins. Zero reverse proxies, zero token scraping, zero API spoofing.
- **True Bidirectional Multi-Turn Handoff** — Agents can pause with `NEED_INPUT`; `reply` or `cycle --resume-job` resumes the **exact native backend session** without losing context.
- **Composable Automation (`cycle`)** — Combines `Worker → Mechanical Gate → optional Verify Gate → optional Independent Reviewer → Auto-Fix`. Use `--no-review` for worker/verify-only cycles, or `review` as a separate opt-in step.
- **Mechanical Safety Gates + One-Click Safe `revert`** — Enforces `--allow` edit whitelists, `--deny` forbidden globs, `HEAD` unchanged by default (`forbid_commit=True`, configurable with `--allow-commit`), `--audit-log-unchanged` SHA-256 invariance, non-git fail-closed checks, and fail-closed zero-diff verification on reviewers. `relaypass revert <job_id>` undoes *only* that job's touched files while preserving unrelated WIP.
- **Bounded Parallelism + Isolated `--worktree` Mode** — Runs up to `--max-concurrent 4` concurrent agents on Windows and POSIX using pure Python stdlib locking (`msvcrt` on Windows, `fcntl` on POSIX): parallel read-only/review agents, disjoint-glob write agents, or automatic detached git worktrees with exported `changes.patch`.
- **Zero Dependencies + `.relaypass.toml` Profiles** — Pure Python 3.11+ standard library (`tomllib`), native Windows `.cmd` launcher, and a vendor-neutral `SKILL.md`.

---

## Design Principles

- **Neutrality and independence:** `relaypass` is a general-purpose, workflow-agnostic CLI tool with zero built-in vendor, model, or workflow bias. All real backends are equal peers.
- **Composable primitives:** Use `start`/`reply`, `start --role readonly`, optional `review`, `cycle`, or `cycle --no-review` independently or in combination.
- **User-owned policy:** Personal model routing, effort tiers, and multi-tier review policies belong in user `.relaypass.toml` profiles or external wrapper tools—not in relaypass defaults.

---

## How Composable Delegation Works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-light.svg">
    <img alt="relaypass Multi-Agent Collaboration & Gate Workflow" src="docs/assets/workflow-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <sub>Interactive workflow diagram: <a href="docs/assets/workflow.html">docs/assets/workflow.html</a></sub>
</p>

---

## Installation

### One-Click AI Install Prompt

Copy and paste into **Claude Code / Codex CLI / Antigravity / Cursor / Qoder CLI** to install, register the Skill, and run read-only verification automatically:

```text
Please install and verify YOIMIYA66/relaypass on my machine:

1. Check prerequisites: `git --version` and Python `3.11+` (`python --version` or `py -3 --version`).
2. Clone `https://github.com/YOIMIYA66/relaypass.git` into a suitable local directory (ask me first if the destination is unclear).
3. Install with `pip install -e .` (zero third-party dependencies — stdlib only), OR on Windows add `<clone-dir>\bin` to User `PATH` (`bin\relaypass.cmd`; optionally pin Python via `RELAYPASS_PYTHON`).
4. Register the vendor-neutral Agent Skill by copying `skills/relaypass/SKILL.md` to `~/.agents/skills/relaypass/SKILL.md`.
5. Run read-only verification: `relaypass --version` and `relaypass probe`, then report which official CLIs (`agy`, `claude`, `codex`, `copilot`, `qodercli`) are available.
6. Guardrails: do NOT spend model credits, do NOT modify existing CLI login tokens, and ask me before creating `~/.config/relaypass/config.toml` or `.relaypass.toml`.
```

### Option 1: Editable Python Install (Windows / macOS / Linux)

```bash
git clone https://github.com/YOIMIYA66/relaypass.git
cd relaypass
pip install -e .
relaypass --version
```

### Option 2: Direct Windows Launcher (Zero `pip` Needed)

Add `<clone-dir>\bin` to your User `PATH` and call `relaypass` directly (powered by `bin\relaypass.cmd`; set `RELAYPASS_PYTHON` to pin a specific Python 3.11+ interpreter).

### Register the Agent Skill

`skills/relaypass/SKILL.md` is vendor-neutral and works across Antigravity, Claude Code, Codex CLI, Copilot CLI, Qoder CLI, and standard skill managers:

```bash
mkdir -p ~/.agents/skills/relaypass
cp skills/relaypass/SKILL.md ~/.agents/skills/relaypass/SKILL.md
```

---

## Quickstart

### 1. Probe Installed Official CLIs

```bash
relaypass probe
```

### 2. Optional Project Config (`.relaypass.toml`)

Save recurring multi-agent team defaults once per repo (or globally at `~/.config/relaypass/config.toml`):

```toml
[defaults]
backend = "claude"
model = "<model>"
effort = "<effort>"
reviewer_backend = "codex"
reviewer_model = "<model>"
reviewer_effort = "<effort>"
review = true
deny = ["data/sealed/**"]
audit_logs = ["runs/test_access.log"]
enforce_verify = true
max_fix_rounds = 1

[profiles.verify-only]
review = false

[profiles.cross-backend]
backend = "copilot"
model = "<model>"
reviewer_backend = "qoder"
reviewer_model = "<model>"
```

Inspect resolved layers with `relaypass config show --cwd . --profile verify-only`. Security-restrictive lists (`deny`, `audit_logs`) **union** across global, repo, and CLI layers so narrow profiles never drop repo protections. Set `review = false` in any profile, or pass `--no-review`, to skip independent review. Because repo-local `.relaypass.toml` is loaded automatically from `--cwd` (and `verify_cmds` execute locally when `enforce_verify = true`), pass an explicit `--config` file when targeting untrusted repositories.

### 3. Choose a Composable Workflow

```bash
# 1. Direct single-agent delegation with mechanical allow/deny/audit/git gates
relaypass start --cwd "<repo>" --backend claude --model "<model>" \
  --allow "src/module.py" --brief "Fix edge case X in src/module.py."
relaypass reply <job_id> --message "Keep the public signature unchanged."

# 2. Read-only exploration or audit
relaypass start --cwd "<repo>" --backend codex --model "<model>" \
  --role readonly --brief "Inspect error handling and report findings."

# 3. Automated worker + mechanical gates + verify-only auto-fix loop
relaypass cycle --cwd "<repo>" --backend copilot --model "<model>" \
  --allow "src/module.py" --allow "tests/test_module.py" \
  --verify-cmd "python -m pytest -q tests/test_module.py" \
  --enforce-verify --no-review \
  --brief "Fix edge case X and add a regression test."

# 4. Optional independent same- or cross-backend review
relaypass cycle --cwd "<repo>" --backend qoder --model "<model>" \
  --reviewer-backend claude --reviewer-model "<model>" \
  --allow "src/module.py" --brief "Fix edge case X."
# Equivalently, run `relaypass review <job_id> --backend codex --model "<model>"` after `start`.
```

> **Tips**:
> - `--enforce-verify` runs `--verify-cmd` locally after the worker finishes; failures feed back into the same worker session (or exit `6`) before optional review.
> - `--worktree` runs the selected workflow in an isolated detached git worktree, keeps your main working tree untouched, exports `changes.patch`, and lets multiple overlapping write agents run concurrently on the same repo.
> - Live phase milestones stream to `stderr` while `stdout` stays strict JSON (pass `-q` / `--quiet` to silence `stderr`).

### 4. Bidirectional Follow-Up, Safe Revert & Accept

```bash
# Answer a NEED_INPUT question (exit 2) in the exact same native session and continue the cycle:
relaypass cycle --resume-job <job_id> --message "Use strategy B and keep the public signature unchanged."

# If a worker violates scope (exit 5), cleanly undo ONLY that job's files (preserves unrelated WIP):
relaypass revert <job_id> --reason "gate_failed cleanup"

# Inspect the real diff/patch and desired checks, then accept (cleans worktree unless --keep-worktree):
relaypass accept <job_id> --note "Inspected and accepted"
```

---

## Supported Official CLI Backends

| Backend | Official CLI | Native Session Resume | Read-Only Isolation | Live Status |
| :--- | :--- | :--- | :--- | :--- |
| `agy` | `agy` (`1.5.25+`) | `--conversation <conversation_id>` | Per-round `--settings` `agy_settings.json` (`write_file(*)` / `command(*)` / `mcp(*)` / URL deny rules) + `--sandbox` + stdin `stream-json` | Verified end-to-end |
| `claude` | `claude` | `--resume <session_id>` | `--permission-mode dontAsk` + `--tools Read,Glob,Grep` + `--disallowed-tools Edit,Write,Bash` | Probed + unit-tested |
| `codex` | `codex` | `codex exec resume <thread_id>` | `-s read-only` / `-c sandbox_mode="read-only"` | Probed + unit-tested |
| `copilot` | `copilot` | `--resume=<session_id>` | `--deny-tool write` + `--deny-tool shell` + stdin piping | Probed + unit-tested |
| `qoder` | `qodercli` (`1.1.103+`) | `--resume <uuid>` | `--tools` + `--disallowed-tools Edit,Write,Bash,mcp_call,mcp_get,mcp_list` + native transcript cross-check | Verified end-to-end |
| `fake` | Built-in test stub | Deterministic scripted turns | Full offline CLI & gate testing | Verified in CI |

---

## Mechanical Safety Gates & Exit Codes

| Protection | How It Is Enforced |
| :--- | :--- |
| **Scope allowlist** (`--allow`) | Rejects edits outside allowed globs (per-file SHA-256 isolates pre-existing dirty/untracked files) |
| **Forbidden paths** (`--deny`) | Always wins over `--allow`; unions across global, repo, and CLI layers |
| **No unauthorized commits** | Verifies `git HEAD` is unchanged unless `--allow-commit` is passed |
| **Non-git fail-closed** | Refuses silent no-op gating in non-git folders (`--allow-non-git` to opt out) |
| **Optional verify gate** (`--enforce-verify`) | Runs `--verify-cmd` locally after the worker; auto-fixes or exits `6` before optional review |
| **Audit-log integrity** (`--audit-log-unchanged`) | Verifies exact SHA-256 invariance of protected log files |
| **Fail-closed reviewer** | Fails if a read-only reviewer modifies any file **or** omits an explicit `REVIEW_VERDICT` trailer |
| **Isolated worktrees & safe `revert`** | `--worktree` isolates writes and exports `changes.patch`; `revert` restores pre-job backups and never harms unrelated WIP |
| **Bounded parallelism** (`--max-concurrent 4`) | Concurrent read-only/review/worktree/disjoint-write jobs; blocks overlapping in-place writes (`write_overlap`) and auto-evicts dead PIDs |

| Exit Code | State | Meaning & Next Action |
| :---: | :--- | :--- |
| `0` | `ready_for_final_review` / `completed` / `awaiting_review` / `accepted` / `cancelled` / `reverted` | Ready for the next chosen phase, optional review, or inspect & accept |
| `1` | `error` | Runtime, validation, config, adapter, or concurrency error (`RelayError`); invalid CLI arguments also exit `1` with JSON `error.code == "invalid_args"` |
| `2` | `need_input` | Agent asked a question — call `cycle --resume-job <id> --message "..."` |
| `3` | `blocked` | Hard gate encountered — **stop and escalate to the human user** |
| `4` | `review_failed` | Independent reviewer returned `FAIL` after auto-fix budget exhausted |
| `5` | `gate_failed` / `revert_incomplete` | Mechanical safety gate violated (run `relaypass revert <job_id>`), or `revert` could not safely restore every item (inspect `revert.skipped`) |
| `6` | `verify_failed` | Local `--enforce-verify` command(s) failed after auto-fix budget; reviewer skipped to save credits |

---

## Architecture

```text
relaypass/
├── relaypass/
│   ├── config.py        # Layered .relaypass.toml & global profile loader (stdlib tomllib)
│   ├── core.py          # Data models, prompt wrappers, fail-closed trailer parser
│   ├── process.py       # Cross-platform subprocess runner, PID liveness, atomic lockfile (cross-platform Win32 Job Object + kernel-guarded lockfile)
│   ├── policy.py        # Git SHA-256 snapshot/delta, mechanical gates, verify runner, worktree & safe revert
│   ├── store.py         # Atomic job JSON store + bounded multi-open active slot registry
│   ├── runner.py        # start / reply / review / cycle / accept / cancel / revert orchestration
│   ├── cli.py           # Argparse CLI + semantic exit codes
│   └── adapters/        # Provider-isolated CLI adapters (agy, claude, codex, copilot, qoder, fake)
├── bin/
│   └── relaypass.cmd    # Zero-install Windows launcher
├── docs/assets/         # Vector brand icon & Archify dual-theme workflow diagrams
├── skills/
│   └── relaypass/SKILL.md  # Vendor-neutral Agent Skill
├── tests/               # Offline unit & CLI integration suite (Ubuntu + Windows CI)
├── CHANGELOG.md
├── ACCEPTANCE.md
└── ROLLBACK.md
```

Runtime job logs, worktrees, and round artifacts live outside target repositories: `<repo>/state/` (gitignored) when run from a source checkout, `~/.config/relaypass/state` when installed as a non-editable wheel, or `$RELAYPASS_STATE_DIR` / `--state-dir` when explicitly overridden.

---

## Dev Profile

- `quick-test`: `python -X utf8 -m pytest -q --tb=line tests/test_core_and_policy.py tests/test_store_and_locks.py`
- `full-test`: `python -X utf8 -m pytest -q --tb=line`
- `high-risk`: `relaypass/policy.py` (gates, worktrees, revert), `relaypass/config.py` (security-list merge), `relaypass/store.py` (locks & overlap guard), `relaypass/adapters/qoder.py` (tool denial & transcript verification), `relaypass/process.py` (Windows PID & tree cleanup)
- `do-not-edit`: `LICENSE`, active runtime `state/` files while jobs are running

---

## License & Attribution

Released under the [MIT License](LICENSE).

`qodercli 1.1.103` stream-json schema, built-in `mcp_call` / `mcp_get` / `mcp_list` proxy denial, and native transcript verification findings were informed by MIT-licensed research in [rullerzhou-afk/codex-cli-delegate](https://github.com/rullerzhou-afk/codex-cli-delegate), rewritten from scratch as a cross-platform Windows + POSIX multi-agent collaboration and mechanical gate relay.
