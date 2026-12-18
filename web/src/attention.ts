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
  workerDead?: boolean;
  timestampMs: number;
}

export interface ActiveWorkerItem {
  jobId: string;
  label: string;
  backend?: string;
  model?: string;
  elapsedMinutes: number | null;
  workerAlive: boolean | null;
  target: { view: "xray"; jobId: string };
}

const PRIORITY: Record<AttentionKind, number> = {
  decision: 0,
  approval: 1,
  failure: 2,
  review: 3,
  stuck: 4,
};

const ACTIVE_JOB_STATES = new Set(["running", "cancelling", "queued", "verifying", "reviewing", "fixing", "planning"]);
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
  workerAlive?: boolean | null,
): number | null {
  if (!isActiveJobState(state)) return null;
  if (workerAlive === true) return null;
  const ts = parseTimeMs(updatedAt);
  if (workerAlive === false) {
    if (ts <= 0) return 0;
    return Math.max(0, Math.floor((nowMs - ts) / 60_000));
  }
  if (ts <= 0) return null;
  const elapsed = nowMs - ts;
  if (elapsed < thresholdMs) return null;
  return Math.floor(elapsed / 60_000);
}

export function buildActiveWorkers({
  jobs,
  threads,
  nowMs = Date.now(),
}: {
  jobs: readonly SnapshotJob[];
  threads: readonly ThreadSummary[];
  nowMs?: number;
}): ActiveWorkerItem[] {
  const threadTitleByJobId = new Map<string, string>();
  for (const thread of threads) {
    if (!thread.job_id) continue;
    const title = thread.title?.trim();
    if (title && !threadTitleByJobId.has(thread.job_id)) {
      threadTitleByJobId.set(thread.job_id, title);
    }
  }
  const workers: ActiveWorkerItem[] = [];
  for (const job of jobs) {
    if (!isActiveJobState(job.state) || job.worker_alive === false) continue;
    const task = job.task?.trim();
    const label = threadTitleByJobId.get(job.job_id) || task || job.job_id;
    const startedMs = parseTimeMs(job.created_at) || parseTimeMs(job.updated_at);
    const elapsedMinutes =
      startedMs > 0 ? Math.max(0, Math.floor((nowMs - startedMs) / 60_000)) : null;
    const item: ActiveWorkerItem = {
      jobId: job.job_id,
      label,
      elapsedMinutes,
      workerAlive: job.worker_alive ?? null,
      target: { view: "xray", jobId: job.job_id },
    };
    if (job.backend?.trim()) item.backend = job.backend.trim();
    if (job.model?.trim()) item.model = job.model.trim();
    workers.push(item);
  }
  workers.sort((a, b) => {
    if (a.elapsedMinutes === null && b.elapsedMinutes === null) return a.jobId.localeCompare(b.jobId);
    if (a.elapsedMinutes === null) return 1;
    if (b.elapsedMinutes === null) return -1;
    if (a.elapsedMinutes !== b.elapsedMinutes) return b.elapsedMinutes - a.elapsedMinutes;
    return a.jobId.localeCompare(b.jobId);
  });
  return workers;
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
    const stuckMin = getStuckMinutes(job.state, job.updated_at || job.created_at, nowMs, undefined, job.worker_alive);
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
          workerDead: job.worker_alive === false,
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
