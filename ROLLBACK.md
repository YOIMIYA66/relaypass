# Rollback & Uninstall

`relaypass` is self-contained inside its installation directory and does **not** modify system proxies, CLI authentication credentials, or target repository `.git/config` files. (When `--worktree` is used, Git stores standard detached worktree metadata under `.git/worktrees/`, automatically pruned by `accept`, `cancel`, or `revert`.)

Runtime state (jobs, round logs, lockfiles) defaults to `<repo>/state` when run from a source checkout or editable install (`pip install -e .`), and to `~/.config/relaypass/state` for a non-editable `pip install` install — unless `$RELAYPASS_STATE_DIR` or `--state-dir` overrides it.

## 1. Remove Runtime State Only

To clear recorded jobs, round logs, and lockfiles while keeping the CLI installed:

```powershell
# Ensure no jobs are currently active first
.\bin\relaypass.cmd jobs
# Source/editable checkout:
Remove-Item -Recurse -Force .\state
# Non-editable pip install (default state location):
Remove-Item -Recurse -Force "$HOME\.config\relaypass\state"
```

If you used a custom `RELAYPASS_STATE_DIR` or `--state-dir`, remove that directory instead.

## 2. Unregister Optional Skill / PATH Integration

If you optionally copied or synced `skills/relaypass/` into your agent skill library (for example `~/.agents/skills/relaypass/` or via a skill manager):

1. Remove the installed skill folder or unregister it in your skill manager (e.g., delete `~/.agents/skills/relaypass` and restore from backup if one was taken).
2. If you added `<relay-root>\bin` to your user `PATH` or installed via `pip install -e .`, remove the `PATH` entry or run `pip uninstall relaypass`.

## 3. Clean Up Isolated Provider Session Logs (Optional)

Each official CLI stores its own native session transcripts in its standard user directory (e.g., `~/.qoder/projects/`, `~/.codex/sessions/`, `~/.claude/projects/`). Removing `relaypass` does not break those CLIs; you may leave or prune those native sessions normally.

## 4. Complete Removal

Delete the `<relay-root>` folder. Target repositories remain intact because `relaypass` stores all runtime state outside target workspaces (run `git worktree prune` inside a target repo only if you manually deleted an active `--worktree` directory without `accept`/`cancel`/`revert`).
