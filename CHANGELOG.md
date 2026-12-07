# Changelog

All notable changes to `relaypass` (formerly `agent-relay`) are documented in this file.

## [0.5.0] - 2026-12-07

### Added
- **Official Antigravity CLI (`agy`) backend adapter**: new `relaypass/adapters/agy.py` (`--backend agy`) drives the native `agy` CLI (`1.5.25+`) headlessly via `--input-format stream-json --output-format stream-json` (prompts are written to stdin as NDJSON, bypassing the Windows 32 KB command-line limit) with `--disable-slash-commands`, `--sandbox`, and `--print-timeout <Ns>`; resumes the exact native conversation with `--conversation <conversation_id>` (plus a session-mismatch check); applies strict v0.4.0 model neutrality (no hardcoded default model, fail-closed `agy_model_required` unless `--allow-opaque`, model slugs parsed from `agy models` TSV stdout, explicit `--effort` validated against `low|medium|high|xhigh|max`); isolates each round with a role-scoped per-round `agy_settings.json` written via `--settings` into the round artifact directory (worker `accept-edits` with workspace-only edits, reviewer and readonly in official `default` mode with `write_file(*)` / `command(*)` / `mcp(*)` / URL / git-mutation deny rules; never touches global `~/.gemini/antigravity-cli/settings.json`); strips inherited nested `ANTIGRAVITY_*` session variables while preserving proxy, CA certificate, and user opt-in auth environment variables; and parses both `--output-format json` and `stream-json` output, failing closed on any non-`SUCCESS` status, non-empty `error`, or `finished_reason` (`print_timeout` classified as `agy_timeout`). Status: verified end-to-end on Windows (`agy` `1.5.25`): read-only `probe`, offline unit/fake-CLI tests, live `readonly` `start` + `reply` (`--conversation` resume with prompt-cache hit), live `readonly` runtime denial of `write_file` and `run_command`, and full `cycle --worktree --enforce-verify` (`worker` edit + test + runtime denial of `git commit` -> zero-context `reviewer` `PASS` -> `accept`) with zero edits to global `~/.gemini/antigravity-cli/settings.json`.

## [0.4.1] - 2026-12-06

### Fixed
- **Reviewer `gate_failed` edit tracking**: `review_job` now merges unauthorized reviewer-touched files into `job["touched_files"]` (filtered against `initial_snapshot`) and syncs `changes.patch`, so `revert` never leaves reviewer edits behind and a subsequent `reply` cannot launder them past the mechanical gate.
- **Reviewer config inheritance & locked resume updates**: `review_job` inherits persisted `reviewer_backend`, `reviewer_model`, and `reviewer_effort` from `job.json` (only inheriting model/effort when the backend matches, plus `binary` when matching the worker backend); `cycle --resume-job` no longer lets global config defaults overwrite stored reviewer settings and now wraps resume metadata writes in `store.hold_job`.
- **Qoder error diagnostics & session resumability**: `QoderAdapter.parse_stream_json` extracts `result.errors` and `error_code` (and excludes `bool` from numeric checks), surfaces `errors` in `qoder_nonzero_exit` / `qoder_result_invalid` messages when `stderr` is empty, and only marks error sessions `resumable` when `init_count > 0` or `num_turns` is truthy.
- **Process cleanup, revert resilience & adapter escaping**: `run_cli` and `run_verify_commands` now terminate child process trees on `BaseException` (e.g. `KeyboardInterrupt`), `run_cli` preserves partial `TimeoutExpired` output on secondary timeout, `_sha256_file` hashes symlink targets without dereferencing external files, `revert_touched_files` converts per-file `OSError` into `skipped` (`revert_incomplete`, exit `5`) and unstages worker `git add` on pre-existing unstaged dirty files, `JobStore` guards malformed `active.json` and cleans failed atomic write `.tmp` files, and `CodexAdapter.build_argv` encodes `model_reasoning_effort` with `json.dumps`.
- **Docs**: listed `revert_incomplete` alongside `gate_failed` for exit code `5` in `README.md`, `README.zh-CN.md`, and `skills/relaypass/SKILL.md`, and documented the repo-local `.relaypass.toml` trust boundary (`--config` for untrusted repos).

## [0.4.0] - 2026-12-06

### Changed (Neutrality & Composable Workflows)
- **Strict vendor and model neutrality**: removed built-in `backend="qoder"` default (fail-closed `backend_required` when omitted/unconfigured), removed `QoderAdapter` `ROLE_DEFAULTS`, `MODEL_DEFAULT_EFFORT`, and `probe().recommended` (fail-closed `qoder_model_required` unless `--allow-opaque`), ordered real backends alphabetically (`claude`, `codex`, `copilot`, `qoder`), and removed vendor-specific pairing tables and prescribed review dogma from docs, `skills/relaypass/SKILL.md`, and workflow diagrams.
- **Composable optional review**: added `cycle --review` / `--no-review` and `.relaypass.toml` `review = false` (persisted across `start` and `cycle --resume-job`) so callers can run worker/verify-only cycles finishing in `completed`.
- **Packaging & CI**: upgraded `pyproject.toml` to PEP 639 (`license = "MIT"`, dynamic version) and expanded GitHub Actions CI matrix across `ubuntu-latest` and `windows-latest` with Python `3.11`, `3.12`, and `3.13` plus non-editable UTF-8 smoke tests.

### Added
- **Output-truncation & interrupted-round resilience**: classified `qodercli` `max_tokens`/`tool_use` conflicts as `qoder_output_truncated`, added optional `--max-output-tokens` and `--max-model-request-retries` passthrough, and preserved interrupted/timeout `native_session_id` and partial edits across all four real adapters.
- **Strict CLI & TOML contracts**: invalid CLI arguments exit `1` with JSON `invalid_args` (never colliding with exit `2` `need_input`), enforced positive/non-negative CLI numeric bounds, UTF-8 BOM stripping on `--brief-file`, fail-closed `RELAYPASS_CONFIG` when missing, and strict TOML scalar/section validation.

### Fixed (Security, Gates & Cross-Platform Hardening)
- **Cumulative multi-turn gate enforcement**: `reply_job` advances a compact per-clean-turn `gate_baseline` for non-file invariants (`HEAD`, git index flags, `.git/info/exclude`, `.git/config`, protected audit logs), so legitimate human git operations during a clean `NEED_INPUT` pause do not cause false failures while baselines pinned by `gate_failed`/`error` still block violation laundering. File scope remains cumulative against `initial_snapshot`, and `rounds[].gate.touched_files` on `reply` rounds explicitly records cumulative job-attributable files; `review_job` refuses `gate_failed` jobs (`job_gate_failed`).
- **Git config & exclude tampering**: `.git/config` (and `config.worktree`) hashes are checked alongside `.git/info/exclude`, `assume-unchanged`/`skip-worktree` flags, and ignored files matching `--deny`.
- **Safe Windows launcher**: `bin/relaypass.cmd` invokes Python 3.11+ with `-P`, sets `NoDefaultCurrentDirectoryInExePath=1` to prevent CWD `python.exe`/`python.bat` lookup, and uses no trailing-semicolon `PYTHONPATH`, preventing CWD stdlib shadowing (`secrets.py`, `json.py`, etc.).
- **Safe revert & worktree patch hygiene**: `revert_job` rejects terminal jobs (`accepted`, `cancelled`, `reverted`), reports `revert_incomplete` (exit `5`) when `HEAD` or other protected non-file state still differs from its baseline instead of claiming `reverted`, checks parent-directory symlink containment before restores, avoids following/overwriting symlinks in backups and restores, and removes stale `changes.patch` when cumulative diffs return to empty with `OSError`-safe unlink handling for transient Windows locks.
- **Concurrency, process cleanup & adapter isolation**: cross-platform kernel-guarded lockfiles (`msvcrt` / `fcntl`), Win32 Job Object + POSIX process-group verification cleanup, Windows 64-bit `pid_alive` handles, slot-locked `run_cycle` state writes (`verify_failed` / `completed`), disjoint-allow parallel peer delta isolation, dynamic prompt fencing, template-echo verdict rejection, symlink-safe `git_diff_excerpt`, `--literal-pathspecs`, and `--setting-sources ""` / `--strict-mcp-config` on Claude Code.

## [0.3.0] - 2026-12-02

### Changed
- **Rebranded to `relaypass`** (CLI `relaypass`, Python package `relaypass`, Skill `skills/relaypass/SKILL.md`, repository `YOIMIYA66/relaypass`) to eliminate GitHub name collisions and highlight multi-agent collaboration + handoff + mechanical gate PASS.

### Added
- **Project & global TOML profiles (`relaypass/config.py`)**: zero-dependency `tomllib` loader for `<repo>/.relaypass.toml` and `~/.config/relaypass/config.toml` with `--profile <name>`, `--config <path>`, and `relaypass config show`. Security-restrictive lists (`deny`, `audit_logs`) union safely across layers.
- **Automatic isolated worktree mode (`--worktree`)**: runs Worker + Mechanical Gates + Independent Reviewer inside a detached git worktree under `<state-dir>/worktrees/<job_id>`, leaves the main working tree untouched, exports `changes.patch`, enables parallel overlapping write jobs on the same repo, and auto-cleans on `accept` / `cancel` (`--keep-worktree` to retain).
- **Safe one-click rollback (`relaypass revert <job_id>`)**: reverts strictly files touched by a job (restoring clean tracked files from `HEAD`, deleting newly created files, and restoring pre-existing dirty files from pre-job byte backups without touching unrelated WIP), or removes the isolated worktree.
- **Vector brand icon (`docs/assets/icon.svg`)**: crisp light/dark-compatible SVG emblem embedded in `README.md` and `README.zh-CN.md`.
- **Re-validated Archify `3.3.4` dual-theme workflow diagrams** reflecting `relaypass` v0.3.0 (`.relaypass.toml`, `--worktree`, and `revert`).

## [0.2.0] - 2026-12-02

### Added
- **Mechanical pre-review verification gate (`--enforce-verify`)**: runs `--verify-cmd` locally after file-scope gates, auto-fixes in the exact same Worker session, or exits `6` (`verify_failed`) before spending Independent Reviewer credits.
- **Live `stderr` phase progress**: streams concise milestones to `stderr` while keeping `stdout` strict JSON (`-q` / `--quiet` to suppress).
- **Non-git fail-closed guard**: refuses silent no-op gating in non-git directories (`--allow-non-git` to opt out).
- **Archify-validated dual-theme workflow diagrams** + Actions v7 Ubuntu/Windows CI.

### Fixed
- **Staged changes in review diffs**: `git_diff_excerpt` uses `git diff HEAD -- <files>`.
- **Qoder `permission_denials` transparency**: surfaces `dont_ask` tool denials in round `warnings`.
- **Linux sub-second `.pyc` mtime flake** in `test_runner_and_cli.py` fixed via `python -B`.

## [0.1.0] - 2026-12-02

### Added
- Initial release with official CLI adapters (`qoder`, `codex`, `claude`, `copilot`, `fake`), bidirectional multi-turn `--resume`, mechanical safety gates, bounded multi-open parallelism (`max_concurrent=4`), Windows `.cmd` launcher, and vendor-neutral Agent Skill.
