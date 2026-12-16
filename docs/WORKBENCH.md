# Local Workbench

`relaypass ui` opens a local browser interface for inspecting work, reading gate and review evidence, and making explicit decisions. It reads the same job files and collaboration database as the CLI. It does not launch agents, run arbitrary shell commands, or wake a remote client on its own.

## Start the workbench

Use a checkout or build that contains the workbench. Point it at the same state directory as the CLI, Hub, or private MCP server whose jobs you want to inspect.

```bash
relaypass ui --state-dir ./state --open
relaypass ui --host ::1 --port 8765 --no-open --state-dir ./state
```

Copy the URL printed on startup exactly, including its host and port. Append `?mode=compact` for a narrow side strip. Use `Ctrl+C` to stop the server.

| Flag | Behavior |
| --- | --- |
| `--state-dir PATH` | Use that directory's JobStore and HubStore instead of the resolved default. |
| `--host HOST` | Default: `127.0.0.1`. Also accepts `::1` and `localhost` (bound to IPv4 loopback). |
| `--port PORT` | Default: `0`, which selects a free local port. |
| `--open` / `--no-open` | Open the browser or print the URL only. Default: `--no-open`. |
| `--token TOKEN` | Optional 24–128 character URL-safe ASCII session token. Omit it to generate a random token. |
| `--allow-non-loopback` | Reserved. This workbench still rejects non-loopback binding. |

## Four views

| View | What to check |
| --- | --- |
| **Decision & Approval Inbox** | Open a pending decision or approval. Inspect its bounded context and diff excerpt, resolve a decision with optional `must_preserve` constraints, or record an approval or rejection. Copying a handoff prompt does not send it. |
| **Gate X-Ray** | Compare the unified or split diff with recorded gate, verification, review, and overlap evidence. Inspect allow/deny scope and the recorded secret and Git configuration checks. Apply or Revert requires an explicit confirmation for the selected job. Revert does not undo a patch already applied to the source checkout. |
| **Lineage** | Follow recorded worker, verification, review, fix, and re-review evidence, linked decisions, and external reviews. Warm re-review is marked only if recorded. The view separates blocking and advisory findings, shows cumulative `must_preserve` constraints, and labels partial timelines. Use **Open in Gate X-Ray** to inspect the same job's diff. |
| **Telemetry** | Filter persisted statistics by 7, 30, or 90 days, all time, and optionally a backend. Compare jobs, rounds, job states, gate-pass and rework rates, durations, usage, and top gate-violation groups. These are aggregates for the selected window, not a time-series predictor. |

Use `Cmd/Ctrl+K` to focus the filter and `J` / `K` to move through the current inbox or job list. In the inbox, `A` / `R` focuses the available Approve or Reject button without submitting it. The workbench reads fresh state after actions and when the local server announces changes. Wide and compact views use the same bundled assets; no fonts, libraries, or chart services are fetched remotely.

The **Lineage** first-pass badge is job-specific and can be unknown. **Telemetry** delegates to `relaypass stats` (`collect_stats`); without a first-pass rate recorded by that source, it displays an em dash rather than `1 − rework rate`. Unrecorded latency, credits, or cost are also unavailable, not zero. The overall gate-pass rate is based on checked jobs; each backend row's rate is based on that backend's checked rounds. Rejection percentages are shares of the displayed categories, not of all jobs or an unreported global total. A single job can contribute more than one violation.

## Local-only security

- The listening address is loopback only. The server uses the configured host and actual port to check `Host`; if `Origin` is present it must match the workbench origin. Browser mutation requests must carry the matching origin.
- All mutation routes require the session token in either `X-Relaypass-Token` or `Authorization: Bearer …` (not both). The comparison is constant-time. The bundled client obtains the token via the same-origin bootstrap endpoint and keeps it in memory. Do not share it or put it in a URL.
- Static assets are explicitly whitelisted and responses use a strict Content Security Policy, no-store caching, no MIME sniffing, and no referrer. Untrusted diffs, messages, and findings are rendered as text.
- The browser does not own any job or approval state. JobStore owns job files and patches. HubStore owns collaboration records. Mutations use the same approval, decision, apply, and revert mechanisms as the corresponding local operations.
- This is a single-operator UI for a trusted local machine, not a multi-user authentication boundary. Do not forward its port or expose `relaypass ui` through a tunnel or reverse proxy. Remote clients use the separately configured [Remote MCP](REMOTE_MCP.md) interface. Embedded MCP Apps (`SEP-1865`, `ui://`) are not yet available.

## Loopback JSON and SSE API

These routes serve the bundled UI independently of presentation. They are not a replacement for the remote MCP API.

| Method | Path | Result or JSON body |
| --- | --- | --- |
| GET | `/api/health` | Local readiness status. |
| GET | `/api/bootstrap` | Session token for the local client. |
| GET | `/api/snapshot` | Workbench inbox and job summary. |
| GET | `/api/threads/<thread_id>` | Thread with linked execution state, decisions, approvals, and reviews. |
| GET | `/api/jobs/<job_id>/xray` | Bounded diff and gate, review, and overlap evidence. |
| GET | `/api/jobs/<job_id>/lineage` | Bounded timeline, summary, and constraints; no query parameters. |
| GET | `/api/telemetry?days=30&backend=<id>` | Local statistics. Omit `backend` for all backends; `days` accepts `7`, `30`, `90`, or `all` and defaults to `30`. Backend identifiers use 1–64 ASCII letters, digits, dots, underscores, or hyphens, starting with a letter or digit. |
| GET | `/api/events` | Server-sent `state` events with a revision, plus keepalive comments. Refetch the relevant GET route after a revision changes. |
| POST | `/api/approvals/<id>/approve` | Optional `note` string. |
| POST | `/api/approvals/<id>/reject` | Optional `reason` string. |
| POST | `/api/decisions/<id>/resolve` | Required `decision` string; optional `rationale` string and `must_preserve` string array. |
| POST | `/api/jobs/<id>/apply` and `/api/jobs/<id>/revert` | `{"confirm":true}`. The UI does not let the caller override the target path. |

Send JSON objects to the POST routes; errors use `{"error":{"code":"…","message":"…"}}`. Invalid or duplicate telemetry filters return `400 invalid_args`. Read-only routes do not mutate jobs, approvals, or decisions.

## Verification scope

All four views were exercised in a real local browser against seeded state: Inbox and Gate X-Ray (PR #53), then Lineage and Telemetry, including secret redaction, filters, and the compact layout. Cross-platform CI (Ubuntu and Windows, Python 3.11 to 3.13) and the full local test suite passed for the release. This is local single-operator verification, not a multi-user or remote-exposure test.

See the [Collaboration Hub](HUB.md) for the persisted state model and local approval lifecycle.
