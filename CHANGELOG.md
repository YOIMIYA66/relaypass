# Changelog

All notable changes to `relaypass` (formerly `agent-relay`) are documented in this file.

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
