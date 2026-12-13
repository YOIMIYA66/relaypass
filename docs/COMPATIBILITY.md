# Backend Compatibility

`relaypass` supports 11 official headless CLI backends through their installed, officially distributed command-line interfaces. It uses existing official logins and native protocols: no reverse proxies, credential scraping, API spoofing, or preferred model catalog. The built-in `fake` backend is a deterministic test double, not a twelfth official CLI.

## Verification tiers

- **Verified end-to-end (4):** `agy` (`1.5.25+`), `copilot` (`1.0.124`), `kiro` (`kiro-cli 3.7.1`), and `qoder` (`qodercli 1.1.103+`) have passed live local CLI conformance checks.
- **Contract-tested offline (7):** `claude`, `codex`, `cursor`, `dsh`, `gemini`, `grok`, and `opencode` have offline transport, parsing, resume, role-isolation, and gate contract coverage. This tier does not claim live end-to-end verification.
- **Deterministic offline test backend:** `fake` executes scripted turns without an external CLI or model credits.

A backend's tier describes the evidence currently recorded for `relaypass`; it is not a statement about the quality or general capabilities of the underlying CLI or model.

## Compatibility matrix

| Backend | Official CLI & Headless Transport | Native Session Resume | Role Isolation | `--effort` Validation | Credits/Usage Reporting | Verification Tier |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `agy` | `agy` (`1.5.25+`), stdin `stream-json` | `--conversation <conversation_id>` | Per-round `--settings agy_settings.json` and `--sandbox`; worker/read-only write, command, MCP, URL, and git-mutation policies | `low`, `medium`, `high`, `xhigh`, `max`; validated | Native usage counters in raw metadata; turn count | Verified end-to-end (`1.5.25+`) |
| `claude` | `claude -p --output-format json` | `--resume <session_id>` | Worker `acceptEdits` / read-only `dontAsk`; role tool allowlists, disallowed tools, and git-push denies | Passed through to the native CLI | `total_cost_usd` normalized to `cost_usd`; turn count | Contract-tested offline |
| `codex` | `codex exec --json` with piped stdin | `codex exec resume <thread_id>` | Worker/read-only `-s` or `-c sandbox_mode` policies | Passed through as `model_reasoning_effort` | Turn count; no normalized credits or cost | Contract-tested offline |
| `copilot` | `copilot --output-format json --silent` with piped stdin | `--resume=<session_id>` | Role tool allows/denies, including write, shell, and git-mutation controls | Passed through as `--reasoning-effort` | No normalized credits, usage, or cost | Verified end-to-end (`1.0.124`) |
| `cursor` | `cursor-agent` (`agent` fallback) `-p --output-format stream-json` with piped stdin | `--resume <session_id>` | `--force` only for `worker`; read-only roles omit it | Unsupported; fails loudly if set | Native usage in raw metadata and `cost_usd` when emitted; turn count | Contract-tested offline |
| `dsh` | `dsh --profile headless --json --approval-policy never -` with piped stdin and optional per-round `--patch <round_dir/dsh_patch.json>` | `--session-id <session_id>` | `--permission-mode workspace-write` for workers and `read-only` otherwise | `off`, `low`, `high`, `max`; validated | Turn count; no normalized credits or cost | Contract-tested offline |
| `gemini` | `gemini --output-format stream-json -p ""` with piped stdin | `--resume <session_id>` | `--approval-mode auto_edit` for workers and `plan` otherwise | Unsupported; fails loudly if set | Native usage statistics and `cost_usd` when emitted; turn count | Contract-tested offline |
| `grok` | `grok -p --prompt-file <round_dir/prompt.md> --output-format streaming-json --no-auto-update` | `--resume <session_id>` | Workers use `acceptEdits` plus git-push denies; read-only roles use a read-only sandbox and `dontAsk` | Unsupported; fails loudly if set | Native usage in raw metadata and `cost_usd` when emitted; turn count | Contract-tested offline |
| `kiro` | `kiro-cli chat --no-interactive --output-format stream-json` with piped stdin | Exact `--resume-id <session_id>` | Workers use `--trust-all-tools`; read-only roles use `--trust-tools read,grep,glob,fs_read` | `low`, `medium`, `high`, `xhigh`, `max`; validated | Native credits and usage; `cost_usd` when emitted; turn count | Verified end-to-end (`kiro-cli 3.7.1`) |
| `opencode` | `opencode run --format json` with piped stdin | `--session <session_id>` | Per-round `OPENCODE_PERMISSION`; worker edit/bash controls or read-only edit/bash denies | Unsupported; fails loudly if set | Native token usage and `cost_usd` when emitted; turn count | Contract-tested offline |
| `qoder` | `qodercli` (`1.1.103+`) `--print --output-format stream-json` | `--resume <uuid>` | Role `--tools` and `--disallowed-tools`, plus native transcript cross-check | Passed through as `--reasoning-effort` | Native credits and `cost_usd` when emitted; turn count | Verified end-to-end (`qodercli 1.1.103+`) |
| `fake` | Built-in deterministic adapter; no external CLI or network transport | Scripted synthetic session identity | Scripted responses exercise the same worker/read-only mechanical gates | Accepted and recorded for deterministic tests | Scripted `credits` and `cost_usd`; no real usage | Deterministic offline test backend |

Missing usage fields remain `null` or absent rather than being estimated. Backend availability and native protocol behavior can vary by installed CLI version, operating system, account, and configuration; run `relaypass probe --backend <name>` before delegation.

## How to verify and promote a backend

Use the standardized live conformance harness from a source checkout. Replace `<name>` with one backend name and `<model>` with a model already available through that backend's official login. Live verification can consume model credits, so run it only with authorization and a known per-round timeout.

First run the default two-turn read-only check. It creates a throwaway Git repository, verifies a canary response without source modifications, establishes a native session, resumes that exact session, and checks the mechanical gates:

```bash
python scripts/live_e2e.py --backend <name> --model <model>
```

Then run the isolated-worktree check. In addition to the read-only two-turn checks, this verifies a narrowly allowed write, a non-empty exported patch, and an unchanged source worktree:

```bash
python scripts/live_e2e.py --backend <name> --model <model> --mode worktree
```

Add `--json` for the default sanitized machine-readable report or `--markdown` for a sanitized summary. The harness removes its throwaway repository and redacts local paths, usernames, and hostnames from emitted reports.

Promote a backend from **Contract-tested offline** to **Verified end-to-end** only when all of the following hold:

1. The installed binary is the official CLI, invoked through its documented non-interactive protocol over the user's existing official login. There must be zero reverse proxy, token extraction, credential rewriting, API impersonation, or protocol workaround—hence zero added account-ban risk from the transport.
2. Both commands above pass against a recorded official CLI version, with a non-empty first response, no read-only source changes, successful gates, and the same native session identifier across the follow-up turn.
3. The worktree run exports the expected patch while leaving the original worktree unchanged. Any claimed `--effort`, role-isolation, credits, or usage behavior is observed rather than inferred.
4. Offline adapter and CLI contract tests still pass, malformed native output fails closed, and unsupported options fail loudly instead of being silently ignored.
5. The sanitized evidence records the backend, official CLI version, `relaypass` version, platform, mode, and per-check results without credentials, local paths, usernames, hostnames, or a personal model catalog.

Until that evidence exists, keep the backend in the contract-tested tier. The `fake` backend remains solely for deterministic offline tests and must never be presented as live CLI verification.
