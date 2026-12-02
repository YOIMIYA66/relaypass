# agent-relay

Vendor-neutral, Windows-native + cross-platform multi-agent CLI delegation and bidirectional review relay.

Orchestrate official local coding CLIs (`qodercli`, `codex`, `claude`, `copilot`) from any host agent (Antigravity, Claude Code, Codex, Copilot, or shell scripts) with:

- **Official-CLI-only invocation (lowest account risk)**: calls official installed CLIs via your existing login sessions — zero reverse proxies, zero token scraping, zero API spoofing.
- **True bidirectional multi-turn communication**: supports `NEED_INPUT` / `BLOCKED` / `DONE` trailers and resumes the exact native backend session (`--resume` / `codex exec resume`) so the Coordinator and Worker converse like subagents without manual copy-paste.
- **Automated dual-review cycle (`cycle`)**: `Worker -> Mechanical Gate -> Independent Zero-Context Reviewer -> Auto-Fix (same Worker session) -> Coordinator 2nd Review`.
- **Mechanical safety gates**: enforces `--allow` edit whitelists, `--deny` forbidden globs, `HEAD` unchanged (`forbid_commit` by default), protected audit-log SHA-256 invariance (`--audit-log-unchanged`), and strict zero-diff verification on read-only reviewers.
- **Bounded multi-open parallelism**: allows up to `--max-concurrent 4` concurrent jobs (free parallel read-only/review jobs; disjoint-glob or worktree parallel write jobs; automatic dead-PID slot eviction; zero POSIX-only `fcntl`).
- **Zero third-party runtime dependencies**: pure Python 3.11+ standard library.

## Installation & Skill Registration

```bash
# Editable install (exposes `agent-relay` on PATH)
pip install -e .
```

On Windows, you can also add `<relay-root>\bin` to your user `PATH` directly (uses `bin\agent-relay.cmd` with zero pip installation required; set `AGENT_RELAY_PYTHON` if you want to pin a specific Python 3.11+ interpreter).

To register the vendor-neutral Agent Skill (`skills/agent-relay/SKILL.md`) for Antigravity, Claude Code, Codex, Copilot, or a skill manager such as Magpie, copy `skills/agent-relay/` into `~/.agents/skills/agent-relay/` (or import it into your skill library).

## Quickstart

```powershell
# 1. Probe installed official CLIs
.\bin\agent-relay.cmd probe

# 2. Run a full Worker -> Mechanical Gate -> Independent Reviewer cycle
.\bin\agent-relay.cmd cycle `
  --cwd "path\to\repo" `
  --backend qoder --model GLM-5.4 --effort high `
  --reviewer-backend qoder --reviewer-model Kimi-K3.1-Pro --reviewer-effort high `
  --allow "src/module.py" --allow "tests/test_module.py" `
  --verify-cmd "pytest -q tests/test_module.py" `
  --brief "Fix edge case X and add regression test."

# 3. If the worker pauses with exit code 2 (need_input), reply in the same session:
.\bin\agent-relay.cmd cycle --resume-job <job_id> --message "Use strategy B."

# 4. After Coordinator 2nd review & local git commit:
.\bin\agent-relay.cmd accept <job_id> --note "Verified diff and committed."
```

Cross-backend workflows work out of the box (for example `--backend qoder --reviewer-backend codex` or `--backend codex --reviewer-backend claude`).

## Supported Backends

| Backend | Official CLI | Native Multi-Turn Resume | Read-Only Tool Isolation |
| :--- | :--- | :--- | :--- |
| `qoder` | `qodercli` (`1.1.103+`) | `--resume <uuid>` | `--tools` / `--disallowed-tools Edit,Write,mcp_call,mcp_get,mcp_list` + transcript verification |
| `codex` | `codex` | `codex exec resume <thread_id>` | `-s read-only` / `-c sandbox_mode="read-only"` |
| `claude` | `claude` | `--resume <session_id>` | `--permission-mode dontAsk` + `--disallowed-tools Edit,Write` |
| `copilot` | `copilot` | `--resume=<session_id>` | `--deny-tool write` + stdin piping |
| `fake` | Built-in test stub | Scripted deterministic resume | Offline unit/CLI verification |

### Credit-Balanced Qoder Defaults

- **Worker**: `GLM-5.4` (`high`) or `DeepSeek-Flash` (`high`)
- **Independent Reviewer**: `Kimi-K3.1-Pro` (`high`) — higher intelligence on shorter read-only review turns + cross-family diversity
- **Fallback**: `Qwen4-Max` (`xhigh`)
- **Opaque model guard**: `Auto`, `Ultimate`, `Fast`, `Efficient`, `Sonus`, `Cantus` are rejected unless `--allow-opaque` is explicitly passed.

## Exit Codes

| Exit Code | Meaning |
| :--- | :--- |
| `0` | Success (`completed`, `awaiting_review`, `ready_for_final_review`, `accepted`, `cancelled`, or queries) |
| `1` | Runtime, validation, adapter, or concurrency error (`RelayError`) |
| `2` | `need_input` — delegated agent asked a question; call `reply` or `cycle --resume-job` |
| `3` | `blocked` — hard gate encountered; escalate to user |
| `4` | `review_failed` — independent reviewer returned `FAIL` after auto-fix budget exhausted |
| `5` | `gate_failed` — mechanical safety gate violated (out-of-scope edit, forbidden path, unauthorized commit, audit-log tamper, or reviewer edit) |

## Architecture

```
agent_relay/
  core.py        # Data models, prompt wrappers, fail-closed response trailer parser
  process.py     # Cross-platform subprocess runner, PID liveness, atomic lockfile (zero fcntl)
  policy.py      # Git snapshot/delta, glob overlap check, mechanical gate, diff excerpt
  store.py       # Atomic job JSON persistence + bounded multi-open active slot registry
  runner.py      # start / reply / review / cycle / accept / cancel orchestration
  cli.py         # Argparse CLI + semantic exit codes
  adapters/      # Isolated per-provider CLI adapters (qoder, codex, claude, copilot, fake)
skills/
  agent-relay/SKILL.md  # Vendor-neutral Agent Skill (Antigravity / Codex / Claude / Magpie)
```

Runtime job logs and transcripts are stored locally under `state/` (gitignored) or `$AGENT_RELAY_STATE_DIR` / `--state-dir`.

## Dev profile

- `quick-test`: `python -m pytest -q --tb=line tests/test_core_and_policy.py tests/test_store_and_locks.py`
- `full-test`: `python -m pytest -q --tb=line`
- `high-risk`: `agent_relay/policy.py` (mechanical safety gate), `agent_relay/store.py` (locking & write-overlap guard), `agent_relay/adapters/qoder.py` (tool denial & transcript verification), `agent_relay/process.py` (Windows PID & process-tree termination)
- `do-not-edit`: `LICENSE` (MIT terms), active runtime `state/` files while jobs are running

## Verification & Rollback

- Empirical smoke-test results: see [ACCEPTANCE.md](ACCEPTANCE.md)
- Reversible uninstall / host-config cleanup: see [ROLLBACK.md](ROLLBACK.md)

## License & Attribution

Released under the [MIT License](LICENSE).

Qoder CLI (`qodercli 1.1.103`) stream-json schema, built-in `mcp_call`/`mcp_get`/`mcp_list` proxy denial, and session transcript cross-checking findings were informed by MIT-licensed research in [rullerzhou-afk/codex-cli-delegate](https://github.com/rullerzhou-afk/codex-cli-delegate), rewritten from scratch as a cross-platform Windows + POSIX package with multi-backend bidirectional orchestration and mechanical gates.
