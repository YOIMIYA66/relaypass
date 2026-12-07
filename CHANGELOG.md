# Changelog

All notable changes to `relaypass` (formerly `agent-relay`) are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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

## [0.1.0] - 2026-12-02

### Added
- Initial release with official CLI adapters (`claude`, `codex`, `copilot`, `qoder`, `fake`), bidirectional multi-turn session resume, mechanical safety gates, bounded multi-open parallelism (`max_concurrent=4`), Windows `.cmd` launcher, and vendor-neutral Agent Skill.

[0.5.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/YOIMIYA66/relaypass/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/YOIMIYA66/relaypass/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/YOIMIYA66/relaypass/releases/tag/v0.2.0
