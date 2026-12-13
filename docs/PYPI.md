# relaypass

**Vendor-Neutral Multi-CLI Delegation, Bidirectional Handoff & Mechanical Safety Gates.**

`relaypass` drives the official local coding-agent CLIs you already have installed (`agy`, `claude`, `codex`, `copilot`, `cursor`, `dsh`, `gemini`, `grok`, `kiro`, `opencode`, `qoder`) through composable primitives: single-agent delegation, read-only exploration, local verification, and independent zero-context review.

- Zero reverse proxies, zero token scraping — existing official CLI logins only.
- Native multi-turn session resume for true bidirectional handoff (`NEED_INPUT` → `reply`).
- Mechanical safety gates: allow/deny globs (with `gate_details` on violations), `HEAD` guard, security-key `.git/config` fingerprinting, audit-log SHA-256 invariance, `--max-files-changed` / `--max-diff-lines` / `--block-secrets` content gates, and fail-closed reviewers.
- Rework efficiency: upfront `verify_cmds` & Fail-Fast prompt contracts, blocking-only fix feedback, capability-gated warm Stage 2 re-review (`--resume-reviewer`) with incremental fix diffs and anti-goalpost-shifting rules, and 1-turn read-only trailer clarification.
- Isolated `--worktree` execution with exported `changes.patch`, configurable bounded parallelism (`RELAYPASS_MAX_CONCURRENT` / `--max-concurrent`), and one-click safe `revert`.
- Declarative TOML DAG workflows with dry-run Mermaid previews, checkpoints, parallel fan-out, and synthesis.
- Local execution telemetry (`relaypass stats`), pure-stdlib Draft 2020-12 IDE JSON Schemas (`relaypass schema`), static preflight validation (`relaypass validate` + `relaypass flows graph`), SARIF 2.1.0 audit reports (`relaypass report --format sarif`), phase-aware `watch --job`, and fine-grained CLI `--stream-events` + MCP `notifications/progress` streaming.
- Reproducible zero-credit benchmarks plus full-spec MCP `prompts/list` / `prompts/get`, `resources/templates/list`, and intermediate `notifications/progress`.
- Zero runtime dependencies — Python 3.11+ standard library only.

## Installation

```bash
pip install relaypass
# or run without installing globally:
uvx relaypass doctor --pretty
```

`relaypass` declares no runtime dependencies, so `pip install relaypass` pulls in nothing else.

## Why `relaypass`

- **Official CLIs only** — 11 native local CLIs over your existing logins; no proxied or scraped credentials.
- **True bidirectional handoff** — agents can pause with `NEED_INPUT`; `reply` or `cycle --resume-job` resumes the exact native backend session.
- **Composable automation** — `cycle` composes worker → mechanical gate → optional verify gate → optional independent reviewer → auto-fix.
- **Mechanical gates + safe `revert`** — scope allowlists, forbidden paths, no unauthorized commits, and per-job undo that preserves unrelated work in progress.
- **Zero dependencies** — pure Python 3.11+ standard library (`tomllib`), with a native Windows `.cmd` launcher.

| Dimension | `relaypass` | Manual terminal switching | Single-vendor SDKs | Unofficial API proxies |
| :--- | :--- | :--- | :--- | :--- |
| Official CLI-only (zero ban risk) | Yes — 11 official local CLIs | Yes — driven by hand | No — vendor SDK/API | No — proxied credentials |
| Cross-vendor backends | Yes — every backend is an equal peer | Partial — per-CLI babysitting | No — single vendor | Partial — proxy surface only |
| Native multi-turn resume | Yes — exact native session | No — manual context copying | Partial — vendor thread APIs | No — stateless or emulated |
| Mechanical write/commit/verify gates | Yes — allow/deny, HEAD guard, verify gate | No — human discipline only | No — not provided | No — not provided |
| Independent zero-context review | Yes — fail-closed reviewer verdict | No — same-session self-review | Partial — build it yourself | No — not provided |

## Supported Official Backends

| Backend | Official CLI & headless transport | Native session resume | Verification |
| :--- | :--- | :--- | :--- |
| `agy` | `agy` (`1.5.25+`), stdin `stream-json` | `--conversation <conversation_id>` | Verified end-to-end |
| `claude` | `claude -p --output-format json` | `--resume <session_id>` | Contract-tested offline |
| `codex` | `codex exec --json` with piped stdin | `codex exec resume <thread_id>` | Contract-tested offline |
| `copilot` | `copilot --output-format json --silent` | `--resume=<session_id>` | Verified end-to-end |
| `cursor` | `cursor-agent -p --output-format stream-json` | `--resume <session_id>` | Contract-tested offline |
| `dsh` | `dsh --profile headless --json -` | `--session-id <session_id>` | Contract-tested offline |
| `gemini` | `gemini --output-format stream-json` | `--resume <session_id>` | Contract-tested offline |
| `grok` | `grok -p --output-format streaming-json` | `--resume <session_id>` | Contract-tested offline |
| `kiro` | `kiro-cli chat --no-interactive --output-format stream-json` | `--resume-id <session_id>` | Verified end-to-end |
| `opencode` | `opencode run --format json` | `--session <session_id>` | Contract-tested offline |
| `qoder` | `qodercli --print --output-format stream-json` | `--resume <uuid>` | Verified end-to-end |

Verification tiers are intentionally explicit: `agy`, `copilot`, `kiro`, and `qoder` are verified end-to-end on real local CLIs; `claude`, `codex`, `cursor`, `dsh`, `gemini`, `grok`, and `opencode` are covered by offline contract tests and are not claimed as live end-to-end verification. A built-in `fake` backend provides deterministic scripted turns for offline testing.

## Quick CLI Usage

```bash
# Probe and diagnose installed official CLIs
relaypass probe
relaypass doctor --pretty

# Preview or apply safe state remediation
relaypass doctor --fix-dry-run --pretty
relaypass doctor --fix --pretty

# Generate dynamic shell completions from the live CLI parser
relaypass completions bash
relaypass completions zsh
relaypass completions powershell

# Preview project setup, or write a profile plus Cursor MCP configuration
relaypass init --cwd .
relaypass init --cwd . --mcp cursor --write

# Render one terminal or NDJSON activity snapshot, or track one job's phase timeline
relaypass watch --once --no-color
relaypass watch --once --format json
relaypass watch --job <job_id> --once --no-color

# Build the static docs site from a source checkout
python scripts/build_docs_site.py --out site

# Direct single-agent delegation with mechanical allow/deny/audit/git gates
relaypass start --cwd "<repo>" --backend claude --model "<model>" \
  --allow "src/module.py" --brief "Fix edge case X in src/module.py."
relaypass reply <job_id> --message "Keep the public signature unchanged."

# Read-only exploration or audit
relaypass start --cwd "<repo>" --backend codex --model "<model>" \
  --role readonly --brief "Inspect error handling and report findings."

# Automated worker + gates + verify-only auto-fix loop
relaypass cycle --cwd "<repo>" --backend copilot --model "<model>" \
  --allow "src/module.py" --verify-cmd "python -m pytest -q tests/test_module.py" \
  --enforce-verify --no-review --brief "Fix edge case X and add a regression test."

# Independent same- or cross-backend review
relaypass cycle --cwd "<repo>" --backend qoder --model "<model>" \
  --reviewer-backend claude --reviewer-model "<model>" \
  --allow "src/module.py" --brief "Fix edge case X."

# Land or inspect an isolated worktree patch, then accept
relaypass apply <job_id> --check
relaypass apply <job_id> --accept

# Undo only one job's touched files (preserves unrelated work in progress)
relaypass revert <job_id> --reason "gate_failed cleanup"

# Preview the fail-closed inactive job-state cleanup
relaypass prune --dry-run

# Serve 15 tools, flow checkpoint resources, built-in prompts, and progress notifications over stdio MCP
relaypass mcp --state-dir "<state-dir>"

# Render a persisted job as standalone Markdown, offline HTML5, or SARIF 2.1.0
relaypass report <job_id>
relaypass report <job_id> --format html --output report.html
relaypass report <job_id> --format sarif --output report.sarif

# Validate configs/flows/jobs statically and render a declarative flow DAG
relaypass validate .relaypass.toml --strict --raw
relaypass flows graph examples/flow_pipeline.toml --format ascii --raw

# Preview a declarative TOML DAG without invoking any backend
relaypass flows run examples/flow_pipeline.toml --dry-run

# Run reproducible zero-credit benchmarks and emit a raw Markdown table
relaypass bench --no-probe --runs 1
relaypass bench --no-probe --no-cycle --runs 1 --format markdown --raw

# Summarize local latency, gate pass rate, rework rate, credits/USD spend, and top gate violations
relaypass stats --days 30 --format markdown --raw
relaypass stats --format csv --output stats.csv

# Print or export pure-stdlib Draft 2020-12 JSON Schemas for IDE TOML validation
relaypass schema config --pretty
relaypass schema --output ./schemas

# Stream structured NDJSON phase milestones to stderr while stdout stays strict JSON
relaypass cycle --cwd "<repo>" --backend qoder --model "<model>" \
  --allow "src/module.py" --stream-events --brief "Fix edge case X."

# Inspect or prune persisted flow checkpoints
relaypass flows list --pretty
relaypass flows show <flow_id> --pretty
relaypass flows prune --keep-last 20 --dry-run --pretty
```

`relaypass init` is a dry-run preview unless `--write` is supplied; use `--force` to overwrite existing outputs. `relaypass doctor --fix` performs only safe state remediation, while `--fix-dry-run` previews it. `relaypass watch` refreshes every second without `--once`. The zero-dependency docs builder generates searchable offline HTML, and the source repository's `.github/workflows/docs.yml` provides opt-in GitHub Pages deployment.

The MCP server includes `relaypass_flow_run` for declarative DAG execution and exposes persisted checkpoints as `relaypass://flow/<flow_id>` resources.

`relaypass.flow` composes the same native sessions and mechanical gates from Python:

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
    _, comparison = ctx.synthesize(summaries, agents=[reviewer, reviewer], synthesizer=reviewer)
    print(comparison.response_text)
```

Set `flow_id` for atomic DAG checkpoints and `event_stream` for structured NDJSON events. Resume completed stages with `flow("<repo>", resume_from="implementation-options", event_stream=sys.stderr)`; optional `ansi_progress=True` enables TTY progress.

## Documentation & Links

- [Repository](https://github.com/YOIMIYA66/relaypass)
- [README (English)](https://github.com/YOIMIYA66/relaypass/blob/main/README.md)
- [简体中文文档](https://github.com/YOIMIYA66/relaypass/blob/main/README.zh-CN.md)
- [Changelog](https://github.com/YOIMIYA66/relaypass/blob/main/CHANGELOG.md)
- [Compatibility Matrix](https://github.com/YOIMIYA66/relaypass/blob/main/docs/COMPATIBILITY.md)
- [Hosted Documentation](https://yoimiya66.github.io/relaypass/)
- [MCP Server Guide](https://github.com/YOIMIYA66/relaypass/blob/main/docs/MCP.md)
- [Flow Workflow Guide](https://github.com/YOIMIYA66/relaypass/blob/main/docs/FLOW.md)
- [Publishing Guide](https://github.com/YOIMIYA66/relaypass/blob/main/docs/PUBLISHING.md)
- [Issues](https://github.com/YOIMIYA66/relaypass/issues)

## License

Released under the [MIT License](https://github.com/YOIMIYA66/relaypass/blob/main/LICENSE).
