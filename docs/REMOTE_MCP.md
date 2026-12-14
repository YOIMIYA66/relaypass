# Running relaypass as a remote MCP server

`relaypass mcp --transport http` serves the same gated job operations as the stdio server, but over the
[Model Context Protocol](https://modelcontextprotocol.io) Streamable HTTP transport (`2025-03-26`) so a remote
web MCP client can inspect an authorized project and delegate long-running work to the local agent CLIs. This page
covers the security model, a hardened launch, private tunnel setup, and the recommended client workflow.

For local stdio registration, see [MCP.md](MCP.md).

## Overview and security model

A remote web caller is untrusted by default. It may be steered by prompt injection, may hallucinate paths or
commands, and may time out a long tool call at 30–120 seconds. Exposing a full-privilege filesystem or shell MCP
server to that caller is unsafe. Instead, `relaypass` keeps every mutation server-side and fails closed:

- **Fail-closed workspace lock.** `--allowed-root` pins the one project tree the server may touch. Every tool call
  is re-validated against it; nothing outside the root is readable or writable.
- **Capability lock.** `--allowed-backend`, `--require-worktree`, `--read-only`, and `--disable-verify-cmds`
  bound which agents may run and which commands they may execute, regardless of what the caller requests.
- **Bearer authentication.** Requests must carry `Authorization: Bearer <token>`, compared in constant time. Auth
  is mandatory unless explicitly disabled on a loopback-only listener.
- **Origin validation.** State-changing requests must come from an allowed `Origin`, blocking browser-based
  cross-site abuse.
- **Non-blocking, idempotent async delegation.** Long runs return a `task_id`/`job_id` immediately; the caller polls
  for progress instead of holding one HTTP request open past its timeout. Pass an optional `idempotency_key` (1–128
  printable non-whitespace characters) on `relaypass_dispatch` so HTTP retries return the existing task with
  `deduplicated: true` instead of launching duplicate model runs; reusing a key with different arguments fails closed
  with `idempotency_conflict`.
- **Incremental progress and explicit terminal states.** `relaypass_poll` and `relaypass_wait` return incremental
  `cursor`/`next_cursor` pagination, live status, `elapsed_ms`, gate details, and bounded diff/log summaries alongside
  `created_at`/`updated_at`/`finished_at` timestamps; `relaypass_wait` also reports `timed_out` and `waited_ms`.
  Terminal task states are `completed`, `failed`, `aborted`, and `cancelled`.
- **Bounded read-only context.** `relaypass_repo_status`, `relaypass_repo_diff`, and `relaypass_repo_read` expose
  just enough repository context with byte caps, path confinement, and secret redaction — never a raw shell.

## Quick start

Launch a hardened listener bound to loopback:

```bash
export RELAYPASS_MCP_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
relaypass mcp --transport http \
  --host 127.0.0.1 \
  --port 8765 \
  --allowed-root "<project>" \
  --allowed-backend "<cli>" \
  --require-worktree \
  --disable-verify-cmds \
  --token-env RELAYPASS_MCP_TOKEN
```

- `<project>` is the single repository tree the caller may inspect and delegate against.
- `<cli>` is any installed official backend CLI name the caller is allowed to drive.
- `--token-env` names the environment variable holding the Bearer token; keep the value out of logs and configs.

### Liveness and session lifecycle

Check the process is up before pointing a tunnel at it:

```bash
curl -fsS http://127.0.0.1:8765/health
```

`GET /health` returns a small JSON object with an `ok`/`status` field and does not require a Bearer token. It is a
readiness probe only — it never touches a backend.

Streamable HTTP session handling follows the spec:

1. The client `POST`s `initialize` to `/mcp`; the response carries an `Mcp-Session-Id` header.
2. The client sends `Mcp-Session-Id` on every subsequent request so the server can resume the session and its
   progress stream.
3. `DELETE /mcp` (or an idle timeout) ends the session; a later request without a valid ID gets a fresh session.

## Recommended private tunnel: OpenAI Secure MCP Tunnel

The recommended way to reach a loopback-bound relaypass server from a remote web MCP client is an **outbound-only
private tunnel**, such as the official OpenAI Secure MCP Tunnel. The local host dials out to the tunnel service;
there is no public inbound port, so the machine is never directly exposed to the internet.

Workflow:

1. Run `relaypass mcp --transport http --host 127.0.0.1 ...` exactly as above, with a strong Bearer token.
2. Start the official tunnel client configured for your relaypass endpoint (`http://127.0.0.1:8765/mcp`) and token.
3. Confirm the tunnel client reports a connected, healthy state.

Verify:

```bash
curl -fsS http://127.0.0.1:8765/health              # local readiness
curl -fsS -H "Authorization: Bearer $RELAYPASS_MCP_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' \
  http://127.0.0.1:8765/mcp                          # auth + protocol round-trip
```

If the local probe succeeds but the remote client cannot connect, the fault is in the tunnel, not relaypass.

## Fallback tunnel: Cloudflare Named Tunnel

When a private tunnel is unavailable, a user-owned Cloudflare **Named** Tunnel is a workable fallback. Prefer it
over an ephemeral Quick Tunnel; see the cautions below.

1. **Pin the version.** Install a specific `cloudflared` release and pin it in your automation instead of tracking
   `@latest`, so an upstream release cannot silently change tunnel behavior.
2. **Wait for readiness, don't sleep.** Poll `GET /health` until it returns success before starting the tunnel;
   avoid fixed `sleep` delays that race the server's startup.
3. **Enforce the Bearer header.** Keep relaypass auth enabled and terminate TLS at the tunnel edge so the
   `Authorization: Bearer` header is required end to end.
4. **Keep the root narrow.** Only expose the project you intend remote callers to reach.

Why Quick Tunnel and legacy SSE are discouraged:

- A **Quick Tunnel** hands out a rotating public hostname with no access control at the edge, inviting scanners and
  making the Bearer token your only boundary. A Named Tunnel lets you keep a stable hostname and your own access
  policy.
- The **legacy HTTP+SSE transport** is superseded by Streamable HTTP (`2025-03-26`) and has awkward session and
  reconnection semantics. Use `--transport http` (Streamable HTTP) for remote clients.

## Recommended remote client workflow

1. **Inspect context.** Call `relaypass_repo_status` for branch, HEAD, and working-tree state, then
   `relaypass_repo_diff` and `relaypass_repo_read` for bounded, redacted views of the changes and files you need.
   Every path is confined to `--allowed-root`; every payload is byte-capped and secret-redacted.
2. **Dispatch long-running work.** Call `relaypass_dispatch` with `tool` (`relaypass_start`, `relaypass_cycle`,
   `relaypass_review`, `relaypass_reply`, or `relaypass_flow_run`), `arguments`, and an optional per-intent
   `idempotency_key` (1–128 printable non-whitespace characters). It returns a `task_id`/`job_id` immediately so the
   HTTP call never blocks past a client timeout. Replaying the same `idempotency_key` with matching arguments returns
   the existing task (`deduplicated: true`) without running the worker twice; reusing the key with different arguments
   fails closed with `idempotency_conflict`.
3. **Poll incrementally.** Use `relaypass_wait` with `max_wait_seconds <= 25`, or `relaypass_poll` with the returned
   `cursor`, to fetch new phase events, live status, `elapsed_ms`, gate details, and bounded diff/log summaries, along
   with `created_at`/`updated_at`/`finished_at` timestamps. Use `next_cursor` and `has_more_events` to page
   incrementally; `relaypass_wait` also reports `timed_out` and `waited_ms`. Keep each poll short and loop until the
   job reaches an explicit terminal state (`completed`, `failed`, `aborted`, or `cancelled`).
4. **Inspect and apply.** Read `relaypass_report` and `relaypass_stats` for the rendered audit and metrics, then
   apply or revert with `relaypass_apply` / `relaypass_revert` under the server-side gates.

## Hardening checklist and `relaypass doctor`

- Never bind `0.0.0.0` without TLS and authentication in front of it.
- Never run `--allow-no-auth` outside loopback; it is for a single trusted local process only.
- Keep `--allowed-root` as narrow as possible — one project, not a home directory.
- Prefer `--require-worktree` so delegated edits land in an isolated worktree, not your live checkout.
- Prefer `--disable-verify-cmds`, or an explicit `--verify-cmd-allow` list, so a remote caller cannot execute
  arbitrary commands.
- Pin tunnel client versions and gate tunnel startup on a successful `/health` probe.
- Run `relaypass doctor` to confirm the remote MCP policy configuration: listener host/port, auth wiring, allowed
  root and backends, and worktree/verify restrictions.
