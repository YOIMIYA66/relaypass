# Local Workbench

`relaypass ui` opens a local browser interface for inspecting work, reading gate and review evidence, and making explicit decisions. It reads the same job files and collaboration database as the CLI. It does not launch agents, run arbitrary shell commands, or wake a remote client on its own.

<p align="center">
  <img alt="relaypass Local Workbench — Gate X-Ray with inline P1 diff annotations and mechanical scope badges" src="assets/workbench-gate-xray.png" width="100%">
</p>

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
| `--notify` | Show desktop alerts for new pending decisions and approvals. Off by default. |

### Desktop alerts

Run `relaypass ui --notify` or `relaypass watch --notify` against the shared state directory. Use one monitor to avoid duplicate alerts. Each process skips existing tickets on startup and checks for new pending tickets every two seconds in the UI or every watch tick. A single `watch --once` snapshot cannot monitor future tickets.

Alerts show a ticket type and handoff prompt. Generated ticket and thread IDs may appear on the lock screen. Custom IDs and free-form content stay hidden. Open the inbox to read the request and inspect evidence before acting. Alerts never resolve a decision or grant approval. Delivery depends on desktop permissions and PowerShell WinRT on Windows, `osascript` on macOS or `notify-send` on Linux. On a headless machine, use the inbox directly.

## Five views

| View | What to check |
| --- | --- |
| **Threads & Artifacts** | Search collaboration threads by title, goal, ID, repo, or message text; filter by state and archive status; inspect message history, linked tickets, and SHA-256 verified artifacts in the built-in unified/split diff viewer; copy wake-up prompts; close/reopen, archive/restore, **close & archive** in one click, or batch soft-archive stale threads with a live `dry_run` preview (`1d`/`3d`/`7d`/`14d`/`30d`). |
| **Decision & Approval Inbox** | Switch between `Pending`, `Resolved`, and `All` tickets. Inspect bounded context and diff excerpts, resolve decisions with optional `must_preserve` constraints, or record approvals and rejections. Copying a handoff prompt does not send it. |
| **Gate X-Ray** | Compare the unified or split diff with recorded gate, verification, review, and overlap evidence. Click any diff line number (in unified or split view) to attach severity-graded (`P0`–`P3`) inline annotations with optional behavior tags (e.g. `gate_bypass`, `scope_creep`, `security_boundary`), delete open notes, and submit open annotations directly as a `CHANGES_REQUESTED` external review with a ready-to-copy blocking-only rework prompt. Inspect allow/deny scope and the recorded secret and Git configuration checks. Apply or Revert requires an explicit confirmation modal for the selected job. Revert does not undo a patch already applied to the source checkout. |
| **Lineage** | Follow recorded worker, verification, review, fix, and re-review evidence, linked decisions, and external reviews. Includes an inline `LineageDag` overview and side-by-side parallel reviewer wave cards grouped by `review_group`. Warm re-review is marked only if recorded. The view separates blocking and advisory findings, shows cumulative `must_preserve` constraints, and labels partial timelines. |
| **Telemetry** | Filter persisted statistics by 7, 30, or 90 days, all time, and optionally a backend. Compare jobs, rounds, job states, first-pass/gate-pass/rework rates, durations, usage, and top gate-violation groups rendered as local SVG bars. These are aggregates for the selected window, not a time-series predictor. |

The left dock also displays the local **Private Tunnel & Authorized Roots** readiness status (`/api/tunnel`), allowing one-click filtering of threads by authorized repository. A top **AttentionStrip** highlights pending decisions, approvals, failures, reviews, and stuck or offline workers (using tri-state `worker_alive` detection from active slots so long-running live workers are not flagged as stuck), alongside an **ActiveWorkersStrip** grouped by task goal. Findings and decisions surface `uncited` / `unverified` evidence badges checked strictly against loaded catalogs, and core polling uses `Promise.allSettled` with per-source `Stale` badges instead of wiping the view on transient errors. Use `Cmd/Ctrl+K` to open the native Command Palette to jump across views, threads, jobs, language (`中文 / EN`), or theme (`System` / `Light` / `Dark`). Wide and compact (`?mode=compact`, with slim horizontal tabs) layouts use the same offline bundled assets (`relaypass/ui_assets/`); no fonts, libraries, or chart services are fetched remotely. To rebuild the frontend during development, run `pnpm install && pnpm run build` inside `web/`.

**Lineage** shows `GATE_PASSED` when a round passed its gate and has no explicit verdict or failed verification. The first-pass badge is job-specific and can be unknown.

**Telemetry** uses `relaypass stats`. Filtering by backend counts jobs owned by that backend, falling back to the first worker when ownership is missing. A reviewer alone does not own a job. First-pass rate counts successful jobs with passing gate or review evidence, no rework and no recorded failure. The denominator includes measured successes and failures, excluding active jobs, ambiguous outcomes and jobs without rounds. Independent review failures count even when filtering by worker. Missing rates, latency, credits and cost appear as an em dash. The overall gate-pass rate is based on checked jobs; each backend row's rate is based on that backend's checked rounds. Rejection percentages are shares of the displayed categories, not of all jobs or an unreported global total. A single job can contribute more than one violation.

## Local-only security

- The listening address is loopback only. The server uses the configured host and actual port to check `Host`; if `Origin` is present it must match the workbench origin. Browser mutation requests must carry the matching origin.
- Hub reads (threads, artifacts, inbox and tunnel) and all mutation routes require the session token in either `X-Relaypass-Token` or `Authorization: Bearer …` (not both). The comparison is constant-time. The bundled client obtains the token via the same-origin bootstrap endpoint and keeps it in memory. Do not share it or put it in a URL.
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
| GET | `/api/threads` | Summaries and repository filters. Supports `query`, `cwd`, `state`, `include_archived=0` or `1` and `limit` (default 50). |
| GET | `/api/threads/<thread_id>` | Linked execution state, decisions, approvals, reviews, recent messages (`messages_limit` defaults to 100), artifact metadata and wake-up prompt. |
| GET | `/api/artifacts/<artifact_id>` | Verified UTF-8 preview. `offset` and `max_chars` apply after redaction. Base64 uploads show verified metadata only. Use [Hub CLI](HUB.md#verified-artifacts) for exact bytes. |
| GET | `/api/tunnel` | Configuration presence, authorized directories, process and readiness status. |
| GET | `/api/inbox` | Use `status=pending` (default), `resolved` or `all` for decision and approval history. |
| POST | `/api/threads/<thread_id>/archive` | Boolean `archived` controls visibility in default lists. |
| POST | `/api/threads/<thread_id>/state` | Set `state` to `open` or `closed`. |
| POST | `/api/threads/<thread_id>/close-archive` | Empty JSON object `{}`. Atomically sets `state="closed"` and `archived=true`. |
| POST | `/api/threads/prune` | Soft-archive stale threads: `older_than_days` (`1`–`3650`, default `7`), optional `cwd`, boolean `dry_run` (default `false`), boolean `close` (default `true`). Skips waiting/pending/active-job threads. |
| GET | `/api/jobs/<job_id>/xray` | Bounded diff, gate/review/overlap evidence, and persisted inline `annotations`. |
| POST | `/api/jobs/<job_id>/annotations` | Create an inline diff annotation (`path`, `line`, `comment`, optional `side`, `severity`, `behavior_tag`, `line_excerpt`). Requires `Origin` and `Authorization: Bearer …`. |
| POST | `/api/jobs/<job_id>/annotations/delete` | Delete an `"open"` annotation (`{"annotation_id":"…"}`). Requires `Origin` and `Authorization: Bearer …`. |
| POST | `/api/jobs/<job_id>/annotations/submit-rework` | Package open annotations into a `CHANGES_REQUESTED` review and blocking-only `rework_prompt` (`annotation_ids`, `summary`, `thread_id` all optional). Requires `Origin` and `Authorization: Bearer …`. |
| GET | `/api/jobs/<job_id>/lineage` | Bounded timeline, summary, and constraints; no query parameters. |
| GET | `/api/telemetry?days=30&backend=<id>` | Local statistics. Omit `backend` for all backends; `days` accepts `7`, `30`, `90`, or `all` and defaults to `30`. Backend identifiers use 1–64 ASCII letters, digits, dots, underscores, or hyphens, starting with a letter or digit. |
| GET | `/api/events` | Server-sent `state` events with a revision, plus keepalive comments. Refetch the relevant GET route after a revision changes. |
| POST | `/api/approvals/<id>/approve` | Optional `note` string. |
| POST | `/api/approvals/<id>/reject` | Optional `reason` string. |
| POST | `/api/decisions/<id>/resolve` | Required `decision` string; optional `rationale` string and `must_preserve` string array. |
| POST | `/api/jobs/<id>/apply` and `/api/jobs/<id>/revert` | `{"confirm":true}`. The UI does not let the caller override the target path. |

Send JSON objects to the POST routes; errors use `{"error":{"code":"…","message":"…"}}`. Invalid or duplicate telemetry filters return `400 invalid_args`. Read-only routes do not mutate jobs, approvals, or decisions.

## Verification scope

All five views (Threads & Artifacts, Inbox, Gate X-Ray, Lineage, Telemetry), Light/Dark themes, `中文 / EN` localization, and the Command Palette were exercised in a real local browser against seeded state, with zero console errors or CSP violations. Cross-platform CI (Ubuntu and Windows, Python 3.11 to 3.13) and the full local test suite passed for the release. This is local single-operator verification, not a multi-user or remote-exposure test.

See the [Collaboration Hub](HUB.md) for the persisted state model and local approval lifecycle. To export privacy-sanitized round-level failure cases (mechanical gate blocks, verification failures, blocking review findings, and human Gate X-Ray inline annotations) into TraceDance-style JSONL for local regression tracking, run `relaypass eval export --state-dir ./state [--output cases.jsonl] [--kind gate|verify|review|annotation|all] [--format jsonl|json]`.
