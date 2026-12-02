# Changelog

All notable changes to `agent-relay` are documented in this file.

## [0.2.0] - 2026-12-02

### Added
- **Mechanical pre-review verification gate (`--enforce-verify`)**: runs `--verify-cmd` locally after the Worker passes file-scope gates, automatically feeds failing stdout/stderr back into the **exact same Worker session** to fix, or exits with code `6` (`verify_failed`) before spending Independent Reviewer credits.
- **Live `stderr` phase progress**: streams concise milestone lines (`worker -> gate -> verify -> reviewer`) to `stderr` while keeping `stdout` strict JSON (`-q` / `--quiet` to suppress).
- **Non-git fail-closed guard**: refuses silent no-op gating when `--allow`, `--deny`, or read-only roles are requested in a non-git directory (`--allow-non-git` to explicitly opt out).
- **Archify-validated dual-theme workflow diagrams** (`docs/assets/workflow-{light,dark}.svg` and `workflow-zh-{light,dark}.svg` + interactive standalone HTML) embedded in `README.md` and `README.zh-CN.md`.
- **Cross-platform CI on Actions v7**: Ubuntu + Windows across Python 3.11 and 3.12 with zero Node.js 20 deprecation warnings.

### Fixed
- **Staged changes in review diffs**: `git_diff_excerpt` now uses `git diff HEAD -- <files>` when `HEAD` exists so staged-but-uncommitted worker edits are always visible to the Independent Reviewer.
- **Qoder `permission_denials` transparency**: surfaces any `dont_ask` tool denials reported by `qodercli` in round `warnings`.

## [0.1.0] - 2026-12-02

### Added
- Initial release of `agent-relay` with official CLI adapters (`qoder`, `codex`, `claude`, `copilot`, and deterministic `fake`).
- Bidirectional multi-turn session resume (`NEED_INPUT` / `BLOCKED` / `DONE`, `reply`, `cycle --resume-job`).
- Mechanical safety gates (`--allow`, `--deny`, `forbid_commit`, `--audit-log-unchanged`, fail-closed zero-diff reviewer, untracked Python cache filter).
- Bounded multi-open parallelism (`max_concurrent=4`, disjoint write-glob isolation, cross-platform atomic lockfile without `fcntl`, dead-PID auto-eviction).
- Zero third-party dependencies, Windows `.cmd` launcher, and vendor-neutral `skills/agent-relay/SKILL.md`.
