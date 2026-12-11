# Generic stdio MCP client

Any MCP client that can launch a subprocess and speak JSON-RPC 2.0 over its stdin/stdout can drive
`relaypass mcp`. The server has no dependencies beyond the `relaypass` package and needs no environment variables
beyond the ones you choose.

## Launch

| Setting | Value |
| --- | --- |
| `command` | `relaypass` |
| `args` | `["mcp", "--state-dir", "<path-to-state-dir>"]` |
| transport | stdio (binary stdin/stdout), stderr free for logs |

Equivalent shell invocation, for a manual smoke test:

```bash
relaypass mcp --state-dir <path-to-state-dir>
```

Without `--state-dir` the server falls back to the `RELAYPASS_STATE_DIR` environment variable, then to the checkout
`state/` directory in a source checkout, then to the per-user relaypass configuration state directory.

## Framing

The server accepts both framings and answers in the framing each request arrived in:

- **NDJSON** (default): one compact JSON object per line, terminated by `\n`.
- **Content-Length**: a `Content-Length: <n>` header block terminated by a blank line, then exactly `<n>` bytes of
  UTF-8 JSON.

Write NDJSON unless your client already speaks Content-Length.

## Minimal session

1. `initialize` — negotiate the protocol version (`2025-03-26` or `2024-11-05`; an unknown version falls back to the
   latest supported one).
2. `tools/list` — discover the 13 relaypass tools and their JSON Schema arguments.
3. `tools/call` — invoke one tool.
4. Close stdin to shut the server down cleanly (exit code `0`).

Requests sent without an `id` are treated as notifications and answered with nothing.

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"<client-name>","version":"<client-version>"}}}
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"relaypass_probe","arguments":{}}}
```

A successful `tools/call` result carries `isError: false`, one `content` item whose `text` is the compact JSON payload,
and the same payload in `structuredContent`.

## Errors

| Situation | Response |
| --- | --- |
| Unknown tool name | JSON-RPC error `-32602` with `error.data.code == "unknown_tool"`. |
| Any other relaypass failure (bad argument, gate failure, backend error) | Successful JSON-RPC response with `isError: true`; `content[0].text` is `{"error": {"code", "message", "details"}}`. |
| Malformed JSON | JSON-RPC error `-32700`. |
| Not a JSON-RPC 2.0 request | JSON-RPC error `-32600`. |
| Unknown method | JSON-RPC error `-32601`. |
| Unexpected exception inside a tool | JSON-RPC error `-32603`; the loop keeps serving. |

## Rules for client authors

- **Never write to the server's stdout.** stdout is reserved for JSON-RPC; stray tool output is redirected to stderr.
- **Keep stderr for logs.** Progress and diagnostics go there.
- **Pass model overrides through.** `model` is handed to the backend CLI unchanged; use whatever `<model>` identifier
  that CLI accepts.
- **Expect long turns.** `relaypass_cycle` can run several gated rounds; keep the process alive and respect the
  per-turn `timeout` argument (default `900` seconds).
