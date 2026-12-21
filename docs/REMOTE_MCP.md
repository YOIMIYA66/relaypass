# Running relaypass as a remote MCP server

Use a **private stdio tunnel** if your web MCP client supports one. The tunnel client connects outbound
and starts a local relaypass process. No public port is required. If your client needs an HTTPS URL,
use [Streamable HTTP](#streamable-http) behind an authenticated gateway. For a local client alone,
see [MCP.md](MCP.md).

## Private stdio tunnel setup and account switching

### Five-minute quickstart

Have Python 3.11+, relaypass 2.1 or later, and the official tunnel binary for your service installed.
Replace all placeholders, including `tunnel_<32-char-id>`. Use absolute paths. Choose a private
`<state-dir>` outside the allowed repositories. Local and remote MCP hosts must use the same
`--state-dir` to see the same jobs and [collaboration hub](HUB.md). Anyone with access to that
hub may see its history. Use separate state directories for separate trust boundaries.

**1. Register the tunnel.** In the web client's account and organization, create a private tunnel
for a custom MCP app. Save its tunnel ID and put its runtime key in a secret manager. For a custom
icon, use `docs/assets/icon-128.png` (128 × 128, at most 10 KB) from the release assets.

**2. Check compatibility.** The helper expects `tunnel-client` on PATH or an executable supplied
via `--tunnel-bin`. Check its `init --help` and `run --help` before continuing. It must support the
`sample_mcp_stdio_local` sample, `--profile-dir`, `--profile`, `--tunnel-id`, `--mcp-command`, an
`env:` control-plane key reference, `--health.url-file` and `--mcp.stdio-send-initialized-notification`.
The helper stores generated profiles in `<state-dir>/tunnel/profiles` and runs the client in `<state-dir>/tunnel`.
If your binary uses different options, configure it with its own tools and the stdio command below.

**3. Configure the profile.** Have your secret manager inject `CONTROL_PLANE_API_KEY` into the
supervisor environment. Use `--api-key-env OTHER_VARIABLE` to change the variable name. Keep
key values out of command arguments, YAML, transcripts and logs. Initialization uses `--force`
for the selected profile (default `relaypass`). Pick a unique `--profile` if sharing a machine.

```sh
relaypass tunnel init --state-dir "<state-dir>" --tunnel-id "tunnel_<32-char-id>" --root "<project-dir>"
relaypass tunnel roots --state-dir "<state-dir>"
```

Pass `--tool-profile hub-review` to `tunnel init` (or directly to `relaypass mcp`) when the remote client only needs
Collaboration Hub + read-only repository inspection (16 tools instead of all 40). This shrinks remote schema token
overhead and enforces a fail-closed boundary on both `tools/list` and `tools/call`.

Optionally add another trusted repository before startup. Check the list again after changes.

```sh
relaypass tunnel add-root "<second-project-dir>" --state-dir "<state-dir>"
relaypass tunnel roots --state-dir "<state-dir>"
```

**4. Start one supervisor.** On macOS or Linux, run this in a dedicated terminal and use another
terminal for status. For background operation use the launch guidance from `init` or configure your
service manager with the same interpreter, state directory and protected environment.

```sh
relaypass tunnel supervise --state-dir "<state-dir>"
```

On Windows, for unattended sign-in, use the following **instead of** the first `init` and foreground
launch. Enter the key at the hidden prompt. DPAPI protects it for the current Windows user. The logon
task starts `pythonw.exe` and the supervisor decrypts the key in memory. Start the task now with
`restart` so you can check it without signing out.

```powershell
relaypass tunnel init --state-dir "<state-dir>" --tunnel-id "tunnel_<32-char-id>" --root "<project-dir>" --store-dpapi --install-task
relaypass tunnel restart --state-dir "<state-dir>" --wait-seconds 20
```

### Run as a user service on macOS or Linux

`relaypass tunnel service-template` renders a user-level supervisor template without installing it or
copying secrets. It never embeds API keys: keep the key in a `0600` environment file in a `0700`
directory (or an OS keychain/secret manager) and pass `--env-file`. For example, create
`~/.config/relaypass/tunnel.env` containing `CONTROL_PLANE_API_KEY=<secret>` and run
`chmod 600 ~/.config/relaypass/tunnel.env`. Never commit this file. Without `--output` the command is
read-only; `--output <path>` writes atomically and refuses symlinked paths or parents. The JSON
output lists the exact `filename`, `recommended_path`, `install_commands` and `uninstall_commands`.

**macOS (`launchd` LaunchAgent).** Use the `filename` and label printed by the first command.

```sh
relaypass tunnel service-template --platform launchd --state-dir "<state-dir>"
relaypass tunnel service-template --platform launchd --state-dir "<state-dir>" \
  --env-file "$HOME/.config/relaypass/tunnel.env" \
  --output "$HOME/Library/LaunchAgents/<filename>"
launchctl bootstrap gui/$(id -u) "$HOME/Library/LaunchAgents/<filename>"
launchctl kickstart -k gui/$(id -u)/<label>
launchctl bootout gui/$(id -u)/<label>
```

**Linux (`systemd --user`).** Use the unit name printed by the first command.

```sh
relaypass tunnel service-template --platform systemd --state-dir "<state-dir>"
relaypass tunnel service-template --platform systemd --state-dir "<state-dir>" \
  --env-file "$HOME/.config/relaypass/tunnel.env" \
  --output "$HOME/.config/systemd/user/<unit>"
systemctl --user daemon-reload && systemctl --user enable --now <unit>
systemctl --user disable --now <unit>
systemctl --user daemon-reload
```

Optional: run `loginctl enable-linger "$USER"` so the user manager keeps the tunnel running without an
open login session. Pass `--raw` to print only the template text for piping. `--platform auto` chooses
`launchd` on macOS and `systemd` on Linux, and fails closed on other platforms unless `--platform` is
explicit.

**5. Check readiness and connect.**

```sh
relaypass tunnel status --state-dir "<state-dir>"
```

Look for `"pid_alive": true`, `"roots_valid": true` and `"ready": true`. The client binds its health listener to
`127.0.0.1:0` (a dynamically assigned port), and `supervise` passes `--health.url-file` so the client writes
its resolved loopback URL to `<state-dir>/tunnel/health-url.txt` for `/readyz` probes. A restart clears the
previous health URL before starting the new process.
Select the connected tunnel in the app, enable it for the conversation and verify the tool list.

### Diagnose a connection

Run `relaypass tunnel doctor --state-dir "<state-dir>"` as the supervisor user. It checks the
profile and YAML, probes the trusted client's `init --help` and `run --help`, counts authorized
roots, checks credential availability and proxy detection, reports PID, task and readiness, and
records the active `mcp_tools` catalog (`version`, `tool_profile`, `tool_count`, `tools_hash`).
When an upgrade or `--tool-profile` change alters the exported tools compared to the last recorded
snapshot, `mcp_tools` emits a `"warn"` status with `refresh_recommended: true` reminding you to
refresh the connector in your remote MCP client and open a new conversation.
Use `--tunnel-bin "<path>"` to test another trusted executable without changing the profile.
The JSON report gives a hint for each check. Exit code 1 indicates a failure. Exit code 0 means
no check failed (warnings still exit 0). Credential checks are local and cannot establish whether
a key has been revoked.

### How project authorization works

The supervisor's MCP child runs the equivalent of this command. A local stdio client can launch
the same command to use the same state and restrictions.

```sh
python -m relaypass mcp --state-dir "<state-dir>" --allowed-roots-file "<state-dir>/tunnel/projects.txt" --require-worktree --disable-verify-cmds
```

Use a regular UTF-8 file with one existing absolute directory per line, without quotes. Blank lines
and lines beginning with `#` are ignored. A missing, unreadable, symlinked, empty or comment-only
file, a linked ancestor or any invalid directory blocks startup even if separate `--allowed-root` flags are valid.
Those flags add to the file's roots. Omitting both options leaves the root policy unrestricted.

Use `relaypass tunnel remove-root "<project-dir>" --state-dir "<state-dir>"` to withdraw a root.
Stop active access first for urgent removals. Policy loads at process startup, so restart **every**
MCP host that reads the file after editing it. The optional `--restart` flag on root edits prints
a restart command to run separately. To reload the managed tunnel immediately use, for example,
`relaypass tunnel add-root "<project-dir>" --state-dir "<state-dir>" --apply-restart`.
Both root edits save first, then this flag requests a restart and waits up to 20 seconds for readiness.
Check `restarted` and `ready`. Without a profile the edit remains saved and `restarted` is false.
Removing the last root prevents startup. Stop a manual foreground supervisor before starting
another. Never expose a home directory or the state directory. Worktree and verification flags
limit operations, but backend CLIs still run with local user permissions.

### Verify both directions

1. Run `relaypass tunnel status --state-dir "<state-dir>"`. Check readiness and the intended roots.
2. Ask the web client to call `relaypass_repo_status` with `cwd` set to the authorized project.
   Compare its branch and HEAD with local Git.
3. In the web client call `relaypass_thread_create` with a test title and project `cwd`, then
   `relaypass_post_message` with the returned `thread_id`, `sender="remote"` and `body="ping"`.
   In the local MCP client call `relaypass_inbox` for that thread and confirm the text.
4. In the local MCP client call `relaypass_post_message` with the same ID, `sender="local"`
   and `body="pong"`. In the web client read `relaypass_inbox` from the last `next_cursor`
   and confirm the reply. Page while `has_more` is true.

Wake-up prompt for a new conversation:

```text
Use relaypass_thread_get and relaypass_inbox for <thread-id> from cursor <last-cursor>.
Read all new messages, check must_preserve and summarize pending decisions before taking action.
```

For desktop alerts on new decision and approval tickets run `relaypass ui --notify --state-dir "<state-dir>"`.
Ordinary test messages do not trigger ticket alerts.

### Switch accounts or organizations

1. Stop the foreground supervisor or pause its service and disconnect the old app. Revoke the old
   runtime key in the old account. Remove old key injections from any service configuration.
2. Create a new tunnel and runtime key in the **same account and organization as the new web app**.
   A healthy tunnel in another organization can still be invisible to this app.
3. Repeat `init` with the new ID, intended roots and updated environment or a fresh `--store-dpapi`
   prompt. The helper stops the tracked old tunnel PID before reconfiguration. Reuse the state
   directory only when the new account is authorized to read the existing `hub.db`, including
   threads, messages, decisions and approvals. Changing credentials does not erase that database.
4. Run `relaypass tunnel restart --state-dir "<state-dir>"` for a managed restart or relaunch
   the foreground supervisor. Verify the old connection is offline and repeat the four checks above.

### Troubleshooting

| Symptom | Action |
| --- | --- |
| Tunnel offline | Check the binary's supported options, supervisor environment, account, roots, PID and current health URL. A local HTTP 200 alone cannot confirm account access. |
| Icon rejected | Use the 128 px PNG and check the file is at most 10 KB. |
| Windows proxy required | Check the task user's Internet Settings. Explicit HTTP_PROXY or HTTPS_PROXY settings take precedence over automatic proxy detection. |
| Closing the terminal yields `0xC000013A` | Use the Windows logon task with `pythonw.exe` and restart it. |
| Tool list stale | Refresh or reconnect the app and open a new conversation after restarting the MCP host. |
| `WinError 32` during upgrade | Stop processes holding the executable open, upgrade, then launch with `python -m relaypass mcp`. |
| Old account remains online | Stop duplicate supervisors, check the tracked PID, revoke the old key, repeat `init` and restart. |

## Streamable HTTP

For URL-based clients use [MCP](https://modelcontextprotocol.io) Streamable HTTP (`2025-03-26`).
Keep the listener on loopback. Generate a strong independent Bearer token in a private shell and
provision it securely to the client. This example uses Bash.

```bash
export RELAYPASS_MCP_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
relaypass mcp --transport http --host 127.0.0.1 --port 8765 \
  --state-dir "<state-dir>" --allowed-root "<project-dir>" --allowed-backend "<cli>" \
  --require-worktree --disable-verify-cmds --token-env RELAYPASS_MCP_TOKEN
```

Choose an installed backend for `<cli>`. Consider `--read-only` for inspection or `--require-approval`
for high-risk mutations. Keep authentication enabled even when a tunnel forwards to loopback.
Use `--allowed-origin` only for a trusted additional browser origin. When present, the Origin
header must match an allowed origin or loopback.

Check liveness and the authenticated endpoint from a shell with the same token. Supplying the
header on stdin keeps the token out of curl's command arguments.

```bash
curl -fsS http://127.0.0.1:8765/health
printf 'Authorization: Bearer %s\n' "$RELAYPASS_MCP_TOKEN" | \
  curl -fsS -H @- -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' http://127.0.0.1:8765/mcp
```

`GET /health` is unauthenticated and does not invoke a backend. For a session, POST `initialize`
to `/mcp`, send the returned `Mcp-Session-Id` header on subsequent requests, then DELETE `/mcp`
with that header. Reinitialize if the session disappears after a restart.

### Cloudflare Named Tunnel

Prefer an outbound-only private HTTP connector when available. For a user-owned Cloudflare Named
Tunnel, pin the `cloudflared` release, wait for a successful local `/health` probe and route the
protected HTTPS endpoint to `http://127.0.0.1:8765` with the `/mcp` path intact. Require TLS and
access controls at the edge and forward the Bearer header to relaypass. Confirm an unauthenticated
request cannot reach MCP tools. Avoid rotating public Quick Tunnel URLs without edge access control.
Use Streamable HTTP in the client instead of the legacy HTTP+SSE transport.

## Recommended remote client workflow

1. Inspect branch and changes with `relaypass_repo_status`, `relaypass_repo_diff` and `relaypass_repo_read`.
   These tools bound output. Review material before sharing it, even with automated redaction.
2. Use `relaypass_dispatch` for long jobs. Supply `tool`, `arguments` and a unique `idempotency_key`
   (1–128 printable non-whitespace characters). Retries with identical arguments return the original
   task with `deduplicated: true`. Changing the request under that key gives `idempotency_conflict`.
3. Keep the returned `task_id` and `job_id`. Use `relaypass_poll` or `relaypass_wait` with
   `max_wait_seconds <= 25`. Advance `cursor` to `next_cursor` and page through `has_more_events`.
   A wait timeout only ends that wait. Terminal states are `completed`, `failed`, `aborted` and `cancelled`.
4. Review the gate evidence, `relaypass_report` and `relaypass_stats` before authorizing
   `relaypass_apply` or `relaypass_revert`. Run `relaypass doctor` locally for configuration checks.
