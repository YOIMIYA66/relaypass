import type { InboxTicket, SnapshotJob, ThreadSummary } from "./types";

export const STUCK_THRESHOLD_MS = 10 * 60_000;

export type AttentionKind = "decision" | "approval" | "failure" | "review" | "stuck";

export interface AttentionItem {
  id: string;
  kind: AttentionKind;
  label: string;
  target:
    | { view: "inbox"; ticketId: string }
    | { view: "xray"; jobId: string }
    | { view: "threads"; threadId: string };
  stuckMinutes?: number;
  timestampMs: number;
}

const PRIORITY: Record<AttentionKind, number> = {
  decision: 0,
  approval: 1,
  failure: 2,
  review: 3,
  stuck: 4,
};

const ACTIVE_JOB_STATES = new Set(["running", "queued", "verifying", "reviewing", "fixing", "planning"]);
const FAILED_JOB_STATES = new Set([
  "failed",
  "gate_failed",
  "verify_failed",
  "review_failed",
  "blocked",
  "error",
  "denied",
  "budget_exceeded",
]);
const REVIEW_JOB_STATES = new Set(["awaiting_review", "external_review", "ready_for_final_review"]);
const REVIEW_THREAD_STATES = new Set(["needs_revision", "waiting_decision", "waiting_approval"]);

function parseTimeMs(iso: string | null | undefined): number {
  if (!iso) return 0;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? ms : 0;
}

export function isActiveJobState(state: string | null | undefined): boolean {
  return Boolean(state && ACTIVE_JOB_STATES.has(state.trim().toLowerCase()));
}

export function getStuckMinutes(
  state: string | null | undefined,
  updatedAt: string | null | undefined,
  nowMs: number = Date.now(),
  thresholdMs: number = STUCK_THRESHOLD_MS,
): number | null {
  if (!isActiveJobState(state)) return null;
  const ts = parseTimeMs(updatedAt);
  if (ts <= 0) return null;
  const elapsed = nowMs - ts;
  if (elapsed < thresholdMs) return null;
  return Math.floor(elapsed / 60_000);
}

export function buildAttentionItems({
  tickets,
  jobs,
  threads,
  nowMs = Date.now(),
  maxItems = 8,
}: {
  tickets: readonly InboxTicket[];
  jobs: readonly SnapshotJob[];
  threads: readonly ThreadSummary[];
  nowMs?: number;
  maxItems?: number;
}): { items: AttentionItem[]; total: number } {
  const items: AttentionItem[] = [];
  const seen = new Set<string>();
  const ticketThreadIds = new Set<string>();

  for (const ticket of tickets) {
    if (ticket.status.toLowerCase() !== "pending") continue;
    const kind: AttentionKind = ticket.kind === "decision" ? "decision" : "approval";
    const key = `${kind}:${ticket.id}`;
    if (seen.has(key)) continue;
    seen.add(key);
    if (ticket.thread_id) ticketThreadIds.add(ticket.thread_id);
    items.push({
      id: key,
      kind,
      label: ticket.title || ticket.id,
      target: { view: "inbox", ticketId: ticket.id },
      timestampMs: parseTimeMs(ticket.created_at),
    });
  }

  for (const job of jobs) {
    const st = (job.state || "").toLowerCase();
    const ts = parseTimeMs(job.updated_at || job.created_at);
    if (FAILED_JOB_STATES.has(st)) {
      const key = `failure:${job.job_id}`;
      if (!seen.has(key)) {
        seen.add(key);
        items.push({
          id: key,
          kind: "failure",
          label: `${job.job_id}${job.backend ? ` · ${job.backend}` : ""}`,
          target: { view: "xray", jobId: job.job_id },
          timestampMs: ts,
        });
      }
      continue;
    }
    const stuckMin = getStuckMinutes(job.state, job.updated_at || job.created_at, nowMs);
    if (stuckMin !== null) {
      const key = `stuck:${job.job_id}`;
      if (!seen.has(key)) {
        seen.add(key);
        items.push({
          id: key,
          kind: "stuck",
          label: job.job_id,
          target: { view: "xray", jobId: job.job_id },
          stuckMinutes: stuckMin,
          timestampMs: ts,
        });
      }
      continue;
    }
    if (REVIEW_JOB_STATES.has(st)) {
      const key = `review-job:${job.job_id}`;
      if (!seen.has(key)) {
        seen.add(key);
        items.push({
          id: key,
          kind: "review",
          label: job.job_id,
          target: { view: "xray", jobId: job.job_id },
          timestampMs: ts,
        });
      }
    }
  }

  for (const th of threads) {
    if (th.archived) continue;
    if (ticketThreadIds.has(th.thread_id)) continue;
    const st = (th.state || "").toLowerCase();
    if (!REVIEW_THREAD_STATES.has(st)) continue;
    const key = `review-thread:${th.thread_id}`;
    if (seen.has(key)) continue;
    seen.add(key);
    items.push({
      id: key,
      kind: "review",
      label: th.title || th.thread_id,
      target: { view: "threads", threadId: th.thread_id },
      timestampMs: parseTimeMs(th.updated_at || th.created_at),
    });
  }

  items.sort((a, b) => {
    const pd = PRIORITY[a.kind] - PRIORITY[b.kind];
    if (pd !== 0) return pd;
    // Longest-stuck first; everything else newest first.
    if (a.kind === "stuck") return a.timestampMs - b.timestampMs;
    return b.timestampMs - a.timestampMs;
  });

  return { items: items.slice(0, maxItems), total: items.length };
}
