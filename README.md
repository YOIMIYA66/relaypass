<div align="center">

<img src="docs/assets/icon.svg" alt="relaypass icon" width="80" height="80">

# relaypass

**A local-first control plane for coding agents — vendor-neutral multi-CLI delegation, bidirectional handoff & mechanical safety gates.**

Use your local official coding agents (`agy`, `claude`, `codex`, `copilot`, `cursor`, `dsh`, `gemini`, `grok`, `kiro`, `opencode`, `qoder`) through composable primitives—with **zero reverse proxies**, **native multi-turn session resume**, **`.relaypass.toml` profiles**, **isolated `--worktree` execution**, **one-click safe `revert`**, optional verification, and optional independent review.

<p>
  <a href="https://github.com/YOIMIYA66/relaypass/actions/workflows/ci.yml"><img src="https://github.com/YOIMIYA66/relaypass/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://pypi.org/project/relaypass/"><img src="docs/assets/badges/pypi-relaypass.svg" alt="PyPI: relaypass" height="20"></a>
  <img src="docs/assets/badges/python-3-11.svg" alt="Python 3.11+">
  <img src="docs/assets/badges/dependencies-zero-stdlib.svg" alt="Zero Dependencies">
  <img src="docs/assets/badges/platform-windows-macos-linux.svg" alt="Platforms">
  <a href="LICENSE"><img src="docs/assets/badges/license-mit.svg" alt="MIT License"></a>
</p>

**English** · [简体中文](README.zh-CN.md) · [Roadmap](docs/ROADMAP.md) · [Changelog](CHANGELOG.md) · [Acceptance Benchmarks](ACCEPTANCE.md) · [Agent Skill](skills/relaypass/SKILL.md) · [Rollback](ROLLBACK.md)

</div>

<p align="center">
  <img alt="relaypass 15-second terminal demo: probe, isolated worktree cycle with mechanical gates and blind review, and safe apply check" src="docs/assets/terminal-demo.gif" width="92%">
</p>

---

## Why `relaypass`?

`relaypass` is a standalone delegation and safety-gate tool for installed official CLIs. Delegate to one agent, run read-only exploration, add local verification, or compose same- or cross-backend review—without a prescribed host agent, model family, or workflow:

- **Official CLIs Only** — Invokes 11 native local CLIs (`agy`, `claude`, `codex`, `copilot`, `cursor-agent`, `dsh`, `gemini`, `grok`, `kiro-cli`, `opencode`, `qodercli`) via existing official logins. Zero reverse proxies, zero token scraping, zero API spoofing.
- **True Bidirectional Multi-Turn Handoff** — Agents can pause with `NEED_INPUT`; `reply` or `cycle --resume-job` resumes the **exact native backend session** without losing context.
- **Composable Automation (`cycle`)** — Combines `Worker → Mechanical Gate → optional Verify Gate → optional Independent Reviewer → Auto-Fix` with upfront `verify_cmds` injection, blocking-only fix feedback (no `P3` churn), capability-gated warm Stage 2 re-review (`--resume-reviewer` / `--no-resume-reviewer`) with incremental fix diffs and anti-goalpost-shifting rules, and 1-turn read-only trailer clarification. Use `--no-review` for worker/verify-only cycles, or `review` as a separate opt-in step.
- **Mechanical Safety Gates + One-Click Safe `revert`** — Enforces `--allow` edit whitelists (with structured `gate_details` on violations), `--deny` forbidden globs, `HEAD` unchanged by default (`forbid_commit=True`, configurable with `--allow-commit`), security-key `.git/config` fingerprinting (immune to benign concurrent worktree `[branch "<other>"]` writes while keeping `config.worktree` raw-hashed), `--audit-log-unchanged` SHA-256 invariance, `--max-files-changed` / `--max-diff-lines` / `--block-secrets` content gates, non-git fail-closed checks, and fail-closed zero-diff verification on reviewers. `relaypass revert <job_id>` undoes *only* that job's touched files while preserving unrelated WIP.
- **Bounded Parallelism + Isolated `--worktree` Mode** — Runs up to `--max-concurrent` (default `4`; configurable via `.relaypass.toml`, `RELAYPASS_MAX_CONCURRENT`, or CLI) concurrent agents on Windows and POSIX using pure Python stdlib locking (`msvcrt` on Windows, `fcntl` on POSIX): parallel read-only/review agents, disjoint-glob write agents, or automatic detached git worktrees with exported `changes.patch`.
- **Declarative TOML DAGs, Local Telemetry & Zero-Credit Benchmarks** — Preview or execute validated run/cycle/synthesize workflows with checkpoints and Mermaid traces; summarize local job/flow latency, gate pass rates, rework rates, and spend with `relaypass stats`; measure hot paths without model credits via `relaypass bench`.
- **Full-Spec MCP (stdio & Streamable HTTP), Shared Collaboration Hub & Remote Safety Locks** — Exposes 40 tools (including non-blocking, idempotent `relaypass_dispatch` with `idempotency_key`, `relaypass_poll`/`relaypass_wait`, bounded secret-redacted `relaypass_repo_*` reads, `relaypass_stats`, `relaypass_validate`, and 17 SQLite WAL collaboration hub / external reviewer / approval tools), flow checkpoint resources, resource templates, built-in prompts, CLI `--stream-events` NDJSON phase milestones, and intermediate MCP `notifications/progress` ticks over stdio or hardened Streamable HTTP (`--transport http` with Bearer auth, Origin validation, `--allowed-root` / `--require-worktree` / `--require-approval` / `--read-only` / `--disable-verify-cmds` policy locks, local `relaypass approve`/`reject`/`hub snapshot`; see [Remote MCP](docs/REMOTE_MCP.md) and [Collaboration Hub](docs/HUB.md)).
- **Zero Dependencies, `.relaypass.toml` Profiles, Preflight Validation & IDE JSON Schemas** — Pure Python 3.11+ standard library (`tomllib`), native Windows `.cmd` launcher, Draft 2020-12 JSON Schemas (`relaypass schema` + static IDE schemas in `docs/schemas/`), static preflight (`relaypass validate` + `relaypass flows graph`), SARIF 2.1.0 audit export, and a vendor-neutral `SKILL.md`.

### How `relaypass` Compares

| Dimension | `relaypass` | Manual terminal switching | Single-vendor SDKs | Unofficial API proxies |
| :--- | :--- | :--- | :--- | :--- |
| Official CLI-only (zero ban risk) | Yes — 11 official local CLIs over existing logins | Yes — the same CLIs, driven by hand | No — vendor SDK/API instead of the official CLI | No — proxied or scraped credentials |
| Cross-vendor 11 backends | Yes — one tool, every backend is an equal peer | Partial — possible, but per-CLI babysitting | No — locked to a single vendor | Partial — only what the proxy exposes |
| Native multi-turn resume | Yes — `reply` / `cycle --resume-job` in the exact native session | No — manual context copy-paste | Partial — vendor thread APIs only | No — stateless or emulated sessions |
| Mechanical write/commit/verify gates | Yes — allow/deny, HEAD guard, audit-log SHA-256, verify gate | No — human discipline only | No — not provided | No — not provided |
| Zero runtime deps | Yes — Python 3.11+ standard library only | Yes — nothing to install | No — vendor SDK dependency tree | Partial — proxy service dependency |
| Independent zero-context review | Yes — fresh read-only reviewer with fail-closed verdict | No — same-session self-review | Partial — only if you build it | No — not provided |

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

### Option 1: Install from PyPI (Recommended)

```bash
pip install relaypass
# or run without installing globally:
uvx relaypass doctor --pretty
```

`relaypass` declares zero runtime dependencies, so `pip install relaypass` pulls in nothing else.

### Option 2: From Source (Contributors)

```bash
git clone https://github.com/YOIMIYA66/relaypass.git
cd relaypass
pip install -e .
relaypass --version
python -m relaypass --version
```

`python -m relaypass` provides the same CLI as the `relaypass` executable. Installed packages also include the PEP 561 `relaypass/py.typed` marker, so type checkers can use the inline annotations in `relaypass.flow` and the other Python APIs.

Each GitHub Release includes verified wheel, sdist, and `SHA256SUMS.txt` assets. Releases can publish to PyPI with zero-token OIDC Trusted Publishing; see [Publishing relaypass](docs/PUBLISHING.md) for setup and release instructions.

### Option 3: Direct Windows Launcher (Zero `pip` Needed)

Add `<clone-dir>\bin` to your User `PATH` and call `relaypass` directly (powered by `bin\relaypass.cmd`; set `RELAYPASS_PYTHON` to pin a specific Python 3.11+ interpreter).

### One-Click AI Install Prompt

Copy and paste into **Claude Code / Codex CLI / Antigravity / Cursor / Qoder CLI** to install, register the Skill, and run read-only verification automatically:

```text
Please install and verify YOIMIYA66/relaypass on my machine:

1. Check prerequisites: `git --version` and Python `3.11+` (`python --version` or `py -3 --version`).
2. Clone `https://github.com/YOIMIYA66/relaypass.git` into a suitable local directory (ask me first if the destination is unclear).
3. Install with `pip install -e .` (zero third-party dependencies — stdlib only), OR on Windows add `<clone-dir>\bin` to User `PATH` (`bin\relaypass.cmd`; optionally pin Python via `RELAYPASS_PYTHON`).
4. Register the vendor-neutral Agent Skill by copying `skills/relaypass/SKILL.md` to `~/.agents/skills/relaypass/SKILL.md`.
5. Run read-only verification: `relaypass --version` and `relaypass probe`, then report which official CLIs (`agy`, `claude`, `codex`, `copilot`, `cursor-agent`, `dsh`, `gemini`, `grok`, `kiro-cli`, `opencode`, `qodercli`) are available.
6. Guardrails: do NOT spend model credits, do NOT modify existing CLI login tokens, and ask me before creating `~/.config/relaypass/config.toml` or `.relaypass.toml`.
```

### Register the Agent Skill

`skills/relaypass/SKILL.md` is vendor-neutral and works across all supported official CLIs and standard skill managers:

```bash
mkdir -p ~/.agents/skills/relaypass
cp skills/relaypass/SKILL.md ~/.agents/skills/relaypass/SKILL.md
```

---

## Quickstart

### 1. Probe and Diagnose Installed Official CLIs

```bash
relaypass probe
relaypass probe --no-cache
relaypass doctor --pretty
relaypass doctor --no-cache --cwd "<repo>" --backend copilot --backend kiro
relaypass doctor --fix-dry-run --pretty
relaypass doctor --fix --pretty

# Generate completions from the live parser
eval "$(relaypass completions bash)"
relaypass completions zsh
relaypass completions powershell | Out-String | Invoke-Expression
```

`relaypass doctor` reports runtime, Git/worktree readiness, state-directory health, and backend availability in one JSON report. Use `--cwd` to inspect a repository and repeatable `--backend` options to limit backend probes. Successful probes use a binary-fingerprint cache; pass `--no-cache` to either `probe` or `doctor` to bypass cache reads/writes and probe live. `--fix` safely repairs missing state directories, dead stale slots, and corrupt `probe_cache.json`; `--fix-dry-run` previews remediation and takes precedence if both flags are supplied.

Completion output is raw shell script by default, ready for Bash `eval` or PowerShell `Invoke-Expression`; add `--json` (and optionally `--pretty`) for an envelope containing the script and installation hint.

### 2. Initialize a Project and MCP Client

```bash
# Preview a starter profile without writing files (the default)
relaypass init --cwd .

# Write .relaypass.toml and .cursor/mcp.json
relaypass init --cwd . --mcp cursor --write
```

The init wizard detects installed CLIs and returns the generated TOML in its JSON preview. Add `--force` to overwrite existing outputs, `--profile-out` / `--mcp-out` for custom destinations, or `--no-cache` to probe live.

### 3. Optional Project Config (`.relaypass.toml`)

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

Inspect resolved layers with `relaypass config show --cwd . --profile verify-only`. For native TOML autocomplete and validation in VS Code / Cursor / Zed (via Taplo or Even Better TOML), point your file at the hosted static schemas ([`relaypass-config.schema.json`](docs/schemas/relaypass-config.schema.json), [`flow-spec.schema.json`](docs/schemas/flow-spec.schema.json)) or export local copies with `relaypass schema --output ./schemas`. Security-restrictive lists (`deny`, `audit_logs`) **union** across global, repo, and CLI layers so narrow profiles never drop repo protections. Set `review = false` in any profile, or pass `--no-review`, to skip independent review. Because repo-local `.relaypass.toml` is loaded automatically from `--cwd` (and `verify_cmds` execute locally when `enforce_verify = true`), pass an explicit `--config` file when targeting untrusted repositories.

### 4. Choose a Composable Workflow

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

# Preview a declarative TOML DAG without invoking any backend
relaypass flows run examples/flow_pipeline.toml --dry-run

# Run reproducible offline benchmarks without spending model credits
relaypass bench --no-probe --runs 1

# Summarize local latency, gate pass rates, rework, credits, and top gate violations
relaypass stats --days 30 --format markdown --raw
relaypass stats --format csv --output stats.csv

# Print or export pure-stdlib Draft 2020-12 JSON Schemas (config, flow, job)
relaypass schema config --pretty
relaypass schema --output ./schemas

# Run static schema + semantic preflight checks and visualize declarative flow DAGs
relaypass validate .relaypass.toml --strict --raw
relaypass validate examples/flow_pipeline.toml --pretty
relaypass flows graph examples/flow_pipeline.toml --format ascii --raw
relaypass flows graph examples/flow_pipeline.toml --format mermaid --raw

# Enforce content/secret mechanical gates and stream NDJSON phase milestones to stderr
relaypass cycle --cwd "<repo>" --backend qoder --model "<model>" \
  --allow "src/module.py" --max-files-changed 5 --max-diff-lines 200 --block-secrets \
  --stream-events --brief "Fix edge case X."
```

The flow example uses the built-in `fake` backend; remove `--dry-run` to execute its parallel read-only analyses and final synthesis. `relaypass bench` also supports `--format markdown --raw` for a copy-paste-ready table and `--output <path>` for file output. `relaypass stats` summarizes persisted `jobs/` and `flows/` in JSON, Markdown, or CSV (`--days`, `--backend`, `--output`, `--raw`).

> **Tips**:
> - `--enforce-verify` runs `--verify-cmd` locally after the worker finishes; failures feed back into the same worker session (or exit `6`) before optional review.
> - `--worktree` runs the selected workflow in an isolated detached git worktree, keeps your main working tree untouched, exports `changes.patch`, and lets multiple overlapping write agents run concurrently on the same repo.
> - `cycle --max-credits <n> --max-cost-usd <usd>` stops before extra review/fix rounds when cumulative credits or USD cost reach either limit, returning `state="budget_exceeded"` and exit `6`.
> - Live phase milestones stream to `stderr` while `stdout` stays strict JSON (pass `-q` / `--quiet` to silence `stderr`, or `--stream-events` on `start`/`reply`/`review`/`cycle` for pure NDJSON phase events: `worker_started`, `gate_checked`, `verify_started`, `verify_completed`, `review_started`, `review_completed`, `fix_round_started`, `completed`).

### 5. Bidirectional Follow-Up, Safe Revert & Accept

```bash
# Answer a NEED_INPUT question (exit 2) in the exact same native session and continue the cycle:
relaypass cycle --resume-job <job_id> --message "Use strategy B and keep the public signature unchanged."

# If a worker violates scope (exit 5), cleanly undo ONLY that job's files (preserves unrelated WIP):
relaypass revert <job_id> --reason "gate_failed cleanup"

# Inspect the real diff/patch and desired checks, then accept (cleans worktree unless --keep-worktree):
relaypass accept <job_id> --note "Inspected and accepted"

# Dry-run or land a worktree patch; --accept also accepts the job and removes its worktree:
relaypass apply <job_id> --check
relaypass apply <job_id> --accept

# Detect touched-file collisions before landing patches from parallel worktrees:
relaypass apply --check-overlaps <job1> <job2>
```

`relaypass apply` runs `git apply --check` before modifying target files; use `--no-3way` to disable three-way application or `--target-cwd <dir>` to select another destination.

### 6. Prune Inactive Job State

```bash
# Preview the default retention policy (keep 20 newest; prune eligible jobs older than 7 days):
relaypass prune --dry-run

# Keep the newest 50 eligible jobs and prune eligible jobs older than 30 days:
relaypass prune --keep-last 50 --older-than-days 30
```

`--keep-last` and `--older-than-days` are independent filters; when both are set, jobs matching either filter are pruned. Cleanup is fail-closed: active slots, live worktrees, running/cancelling jobs, recent unreadable directories, and symlinks are protected. Use `--dry-run` to inspect the JSON plan without deleting anything.

### 7. Monitor Activity and Build the Docs Site

```bash
# Render one terminal snapshot (with live PHASE), one NDJSON snapshot, or track one job's event timeline
relaypass watch --once --no-color
relaypass watch --once --format json
relaypass watch --job <job_id> --once --no-color

# Build the searchable, zero-dependency static documentation site
python scripts/build_docs_site.py --out site
```

Without `--once`, `relaypass watch` refreshes every second; tune `--interval`, `--limit`, and `--flow-limit` as needed. The docs builder uses only the Python standard library, and `.github/workflows/docs.yml` provides an opt-in GitHub Pages deployment. See the [Compatibility Matrix](docs/COMPATIBILITY.md) locally or browse the [hosted documentation](https://yoimiya66.github.io/relaypass/).

---

## Local Workbench

Use a build that contains the workbench, and select the same state directory as your jobs and Hub session:

```bash
relaypass ui --state-dir ./state --open
```

Add `--notify` to `relaypass ui` or `relaypass watch` for desktop alerts when a new decision or approval needs attention.

The loopback UI shows the Decision & Approval Inbox, Gate X-Ray, Cycle & Rework Lineage, and Grounded Telemetry. It does not launch agents or expose the workbench to remote clients. Append `?mode=compact` for the narrow layout. See the [Workbench guide](docs/WORKBENCH.md) for setup, security, and API details.

<p align="center">
  <img alt="relaypass Local Workbench — Gate X-Ray with inline P1 diff annotations and mechanical scope badges" src="docs/assets/workbench-gate-xray.png" width="100%">
</p>

---

## MCP Server & Audit Reports

For a private stdio connection, use `relaypass tunnel` with a compatible tunnel client. See [Remote MCP](docs/REMOTE_MCP.md) for setup, project authorization and account switching.

Run the zero-dependency stdio MCP server to expose relaypass tools, including `relaypass_flow_run`, plus flow checkpoints at `relaypass://flow/<flow_id>`, `resources/list` / `resources/read` / `resources/templates/list`, three built-in prompts through `prompts/list` / `prompts/get`, and opt-in `_meta.progressToken` `notifications/progress` streaming over JSON-RPC 2.0 (NDJSON and `Content-Length` framing). See [MCP Server Guide](docs/MCP.md) and [`examples/mcp/`](examples/mcp/) for Claude Desktop / Cursor configs. A generic MCP client configuration is:

```json
{
  "mcpServers": {
    "relaypass": {
      "command": "relaypass",
      "args": ["mcp", "--state-dir", "<state-dir>"]
    }
  }
}
```

Stdout is reserved for MCP messages. Generate a persisted job's standalone Markdown report, offline single-file HTML5 report, or SARIF 2.1.0 report (for GitHub Code Scanning / IDE problem matchers) independently of its terminal state:

```bash
relaypass report <job_id>
relaypass report <job_id> --format html --output report.html
relaypass report <job_id> --format sarif --output report.sarif
# Use --raw for unwrapped stdout, --no-patch to omit changes.patch.

# Inspect or prune persisted flow checkpoints:
relaypass flows list --pretty
relaypass flows show <flow_id> --pretty
relaypass flows prune --keep-last 20 --dry-run --pretty
```

---

## Supported Official CLI Backends

| Backend | Official CLI & Headless Transport | Native Session Resume | Role Isolation | Reasoning Effort | Verification |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `agy` | `agy` (`1.5.25+`), stdin `stream-json` | `--conversation <conversation_id>` | Per-round `--settings agy_settings.json` with worker/read-only write, command, MCP, URL, and git-mutation policies + `--sandbox` | `--effort`: `low`, `medium`, `high`, `xhigh`, `max` (validated) | Verified end-to-end (`1.5.25`) |
| `claude` | `claude -p --output-format json` | `--resume <session_id>` | Worker `acceptEdits` / read-only `dontAsk` + role tool allowlists, `--disallowed-tools`, and git-push denies | `--effort` passed through to the native CLI | **Offline contract-tested** |
| `codex` | `codex exec --json` with piped stdin | `codex exec resume <thread_id>` | Worker/read-only `-s` or `-c sandbox_mode` policies | `model_reasoning_effort` passed through | **Offline contract-tested** |
| `copilot` | `copilot --output-format json --silent` with piped stdin | `--resume=<session_id>` | Role tool allows/denies, including write/shell and git-mutation controls | `--reasoning-effort` passed through | Verified end-to-end (`1.0.124`; two-turn read-only `start` + `--resume` `reply` + gate) |
| `cursor` | `cursor-agent` (`agent` fallback) `-p --output-format stream-json` with piped stdin | `--resume <session_id>` | `--force` only for `worker`; read-only roles omit it | Unsupported: fails loudly if set | **Offline contract-tested** |
| `dsh` | `dsh --profile headless --json --approval-policy never -` with piped stdin and optional per-round `--patch <round_dir/dsh_patch.json>` | `--session-id <session_id>` | `--permission-mode workspace-write` for workers, `read-only` otherwise | `off`, `low`, `high`, `max` (validated; others fail loudly) | **Offline contract-tested** |
| `gemini` | `gemini --output-format stream-json -p ""` with piped stdin | `--resume <session_id>` | `--approval-mode auto_edit` for workers, `plan` otherwise | Unsupported: fails loudly if set | **Offline contract-tested** |
| `grok` | `grok -p --prompt-file <round_dir/prompt.md> --output-format streaming-json --no-auto-update` | `--resume <session_id>` | Workers: `--permission-mode acceptEdits` + git-push denies; read-only: `--sandbox read-only --permission-mode dontAsk` | Unsupported: fails loudly if set | **Offline contract-tested** |
| `kiro` | `kiro-cli chat --no-interactive --output-format stream-json` with piped stdin | Exact `--resume-id <session_id>` | Workers: `--trust-all-tools`; read-only: `--trust-tools read,grep,glob,fs_read` | `--effort`: `low`, `medium`, `high`, `xhigh`, `max` (validated) | Verified end-to-end (`kiro-cli 3.7.1`; ACP `stream-json` + credits; two-turn read-only `start` + `--resume-id` `reply` + gate) |
| `opencode` | `opencode run --format json` with piped stdin | `--session <session_id>` | Per-round `OPENCODE_PERMISSION`: worker edit/bash controls or read-only edit/bash denies | Unsupported: fails loudly if set | **Offline contract-tested** |
| `qoder` | `qodercli` (`1.1.103+`) `--print --output-format stream-json` | `--resume <uuid>` | Role `--tools` / `--disallowed-tools` + native transcript cross-check | `--reasoning-effort` passed through | Verified end-to-end (`1.1.103`) |

The built-in `fake` backend provides deterministic scripted turns for full offline CLI and gate testing. Verification tiers are intentionally explicit: `agy`, `copilot` (`1.0.124`), `kiro` (`kiro-cli 3.7.1`), and `qoder` are verified end-to-end on real local CLIs; `claude`, `codex`, `cursor`, `dsh`, `gemini`, `grok`, and `opencode` are covered by offline contract tests, not claimed as live E2E verification. Adapters without a verified effort flag reject `--effort` rather than silently ignoring it.

Third-party `BackendAdapter` subclasses register through `entry_points("relaypass.adapters")` in their package metadata:

```toml
[project.entry-points."relaypass.adapters"]
my_backend = "my_package.adapters:MyAdapter"
```

Plugin discovery is lazy, and plugin names cannot shadow built-in official adapters.

---

## Guardrailed Python Workflow API

`relaypass.flow` composes the same native sessions and mechanical gates from Python, with typed step results, bounded parallel fan-out, read-only synthesis, optional gate-failure auto-revert, atomic checkpoints, event streaming, and Mermaid tracing (see [Flow Guide](docs/FLOW.md) and [`examples/flow_resume.py`](examples/flow_resume.py)):

```python
import sys
from relaypass.flow import agent, flow

writer = agent("codex", "<model>", allow=["src/**"], worktree=True)
reviewer = agent("codex", "<model>", role="readonly")

with flow(
    "<repo>", auto_revert_on_gate_fail=True,
    flow_id="implementation-options", event_stream=sys.stderr,
) as ctx:
    implementations = ctx.parallel([
        ("option-a", writer, "Implement option A in src/."),
        ("option-b", writer, "Implement option B in src/."),
    ])
    summaries = "\n".join(f"{item.stage}: {item.summary}" for item in implementations)
    _, comparison = ctx.synthesize(
        summaries,
        agents=[reviewer, reviewer],
        synthesizer=reviewer,
    )
    print(comparison.response_text)
    print(ctx.to_mermaid())
```

`flow_id` enables atomic DAG checkpoints and `event_stream` emits structured NDJSON events. Recreate the context with `flow("<repo>", resume_from="implementation-options", event_stream=sys.stderr)` to skip successfully completed stages; `ansi_progress=True` optionally adds TTY progress.

Every `AgentSpec` carries its allow/deny/audit/git/verify guardrails. `parallel()` rejects multiple writers sharing one workspace unless every writer uses `worktree=True`; `synthesize()` forces voters and the synthesizer into `readonly`. `StepResult` supports native-session `reply()`, optional `review()`, `accept()`, and `revert()`, while `FlowContext.summary()` reports gate and timing totals.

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
| `6` | `verify_failed` / `budget_exceeded` | Local `--enforce-verify` command(s) failed after auto-fix budget, or `cycle --max-credits` / `--max-cost-usd` stopped further rounds at the configured spend limit |

---

## Architecture

```mermaid
flowchart LR
    A["Coordinator (IDE / Agent / Flow)"] --> B["start / cycle"]
    B --> C["Official Headless CLI (11 backends, isolated worktree)"]
    C --> D["Mechanical Gate (allow/deny, .git hash guards, verify)"]
    D --> E["Zero-Context Reviewer"]
    E --> F["accept / apply / revert"]
```

```text
relaypass/
├── relaypass/
│   ├── __main__.py      # `python -m relaypass` module entry point
│   ├── py.typed         # PEP 561 inline-typing marker
│   ├── config.py        # Layered .relaypass.toml & global profile loader (stdlib tomllib)
│   ├── core.py          # Data models, prompt wrappers, fail-closed trailer parser
│   ├── process.py       # Cross-platform subprocess runner, PID liveness, atomic lockfile
│   ├── policy.py        # Git SHA-256 snapshot/delta, mechanical gates & verify runner
│   ├── policy_worktree.py # Isolated worktrees, patches & safe revert
│   ├── prune.py         # Fail-closed inactive job-state garbage collection
│   ├── store.py         # Atomic job JSON store + bounded multi-open active slot registry
│   ├── runner.py        # Public orchestration facade
│   ├── runner_common.py # Shared acyclic runner types and helpers
│   ├── runner_admin.py  # accept / cancel / revert orchestration
│   ├── runner_cycle.py  # cycle orchestration
│   ├── runner_worker.py # start / reply / review orchestration
│   ├── flow.py          # Guardrailed Python workflows, parallel fan-out & synthesis
│   ├── cli.py           # Argparse CLI + semantic exit codes
│   └── adapters/        # Lazy-loaded provider adapters for 11 official CLIs + fake
├── bin/
│   └── relaypass.cmd    # Zero-install Windows launcher
├── docs/assets/         # Brand icon, terminal demo GIF, Workbench screenshot & dual-theme workflow diagrams
├── skills/
│   └── relaypass/SKILL.md  # Vendor-neutral Agent Skill
├── tests/               # Offline unit & CLI integration suite (Ubuntu + Windows CI)
├── scripts/
│   ├── check_limits.py  # Zero-debt AST size caps & import-cycle checks
│   └── live_e2e.py      # Standardized live E2E conformance runner
├── CHANGELOG.md
├── ACCEPTANCE.md
└── ROLLBACK.md
```

The adapter registry is lazy and thread-safe, so importing `relaypass.adapters` loads no provider submodules. Backend and per-adapter probes run concurrently, while `capture_snapshot()` batches `git rev-parse` and parallelizes independent read-only git queries.

Runtime job logs, worktrees, and round artifacts live outside target repositories: `<repo>/state/` (gitignored) when run from a source checkout, `~/.config/relaypass/state` when installed as a non-editable wheel, or `$RELAYPASS_STATE_DIR` / `--state-dir` when explicitly overridden.

---

## Dev Profile

- `quick-test`: `python -X utf8 -m pytest -q --tb=line tests/test_core_and_policy.py tests/test_store_and_locks.py`
- `full-test`: `python -X utf8 -m pytest -q --tb=line`
- `hygiene`: `python -B -X utf8 scripts/check_limits.py` enforces zero-debt AST limits in CI: every module is `<= 600` effective lines, every function is `<= 120` effective lines, and circular internal imports are forbidden, with no grandfathered baselines.
- `lint-and-typecheck`: `ruff check relaypass tests scripts`, `python -m mypy --ignore-missing-imports relaypass`, and `python -m mypy --ignore-missing-imports --platform win32 relaypass` gate Linux and Windows typeshed parity.
- `live-e2e`: `python scripts/live_e2e.py --backend <name> [--model <m>] [--effort <e>] [--timeout 90] [--mode readonly|worktree] [--json|--markdown]` runs the standardized conformance check against any installed official CLI — it seeds a throwaway git repo with a deterministic canary, probes the backend, runs a two-turn read-only `start` + `reply` in the same native session, optionally adds a scoped `--worktree --allow notes.txt` write check that must export `changes.patch` while leaving the source repo clean, and emits a sanitized JSON or Markdown report (exit `0` pass, `1` fail). Use `--backend fake` for offline runs; `tests/test_live_e2e_harness.py` covers it.
- `contributing-and-security`: see [CONTRIBUTING.md](CONTRIBUTING.md) for development workflow and [SECURITY.md](SECURITY.md) for the support policy and private vulnerability reporting.
- `high-risk`: `relaypass/policy.py` & `relaypass/policy_worktree.py` (gates, worktrees, revert), `relaypass/prune.py` (fail-closed job deletion), `relaypass/config.py` (security-list merge), `relaypass/store.py` (locks & overlap guard), `relaypass/adapters/qoder.py` (tool denial & transcript verification), `relaypass/process.py` (Windows PID & tree cleanup)
- `do-not-edit`: `LICENSE`, active runtime `state/` files while jobs are running

---

## License & Attribution

Released under the [MIT License](LICENSE).

`qodercli 1.1.103` stream-json schema, built-in `mcp_call` / `mcp_get` / `mcp_list` proxy denial, and native transcript verification findings were informed by MIT-licensed research in [rullerzhou-afk/codex-cli-delegate](https://github.com/rullerzhou-afk/codex-cli-delegate), rewritten from scratch as a cross-platform Windows + POSIX multi-agent collaboration and mechanical gate relay.
