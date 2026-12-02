# Rollback & Uninstall

`relaypass` is self-contained inside its installation directory and does **not** modify system proxies, CLI authentication credentials, or target repository git configs.

## 1. Remove Runtime State Only

To clear recorded jobs, round logs, and lockfiles while keeping the CLI installed:

```powershell
# Ensure no jobs are currently active first
.\bin\relaypass.cmd jobs
Remove-Item -Recurse -Force .\state
```

If you used a custom `RELAYPASS_STATE_DIR`, remove that directory instead.

## 2. Unregister Optional Skill / PATH Integration

If you optionally copied or synced `skills/relaypass/` into your agent skill library (for example `~/.agents/skills/relaypass/` or via a skill manager such as Magpie):

1. Remove the installed skill folder or unregister it in your skill manager (`magpie library skill remove relaypass` / delete `~/.agents/skills/relaypass` and restore from backup if one was taken).
2. If you added `<relay-root>\bin` to your user `PATH` or installed via `pip install -e .`, remove the `PATH` entry or run `pip uninstall relaypass`.

## 3. Clean Up Isolated Provider Session Logs (Optional)

Each official CLI stores its own native session transcripts in its standard user directory (e.g., `~/.qoder/projects/`, `~/.codex/sessions/`, `~/.claude/projects/`). Removing `relaypass` does not break those CLIs; you may leave or prune those native sessions normally.

## 4. Complete Removal

Delete the `<relay-root>` folder. Target repositories are completely unaffected because `relaypass` stores zero files inside target workspaces.
