import type {
  AnnotationSeverity,
  AnnotationSide,
  ArtifactPreview,
  DiffAnnotation,
  InboxTicket,
  JobLineageResponse,
  JobXrayResponse,
  RepoFilterItem,
  SnapshotResponse,
  SubmitReworkResult,
  TelemetryResponse,
  ThreadDetail,
  ThreadPruneResult,
  ThreadSummary,
  TunnelStatus,
} from "./types";

let sessionToken = "";
let bootstrapInFlight: Promise<string> | null = null;

export async function bootstrapSession(force = false): Promise<string> {
  if (!force && sessionToken) return sessionToken;
  if (bootstrapInFlight) return bootstrapInFlight;
  bootstrapInFlight = (async () => {
    const res = await fetch("/api/bootstrap", { cache: "no-store", mode: "same-origin", redirect: "error" });
    const data = (await res.json()) as { token?: string; error?: { message?: string } };
    if (!res.ok || !data.token) {
      throw new Error(data.error?.message || `Bootstrap failed (${res.status})`);
    }
    sessionToken = data.token;
    return sessionToken;
  })();
  try {
    return await bootstrapInFlight;
  } finally {
    bootstrapInFlight = null;
  }
}

async function requestJson<T>(
  url: string,
  options?: { auth?: boolean; body?: unknown },
  retriedAuth = false,
): Promise<T> {
  const needsAuth = Boolean(options?.auth || options?.body !== undefined);
  const headers: Record<string, string> = {};
  if (needsAuth) {
    if (!sessionToken) {
      await bootstrapSession();
    }
    headers["Authorization"] = `Bearer ${sessionToken}`;
  }
  const init: RequestInit = {
    cache: "no-store",
    mode: "same-origin",
    redirect: "error",
    headers,
  };
  if (options?.body !== undefined) {
    init.method = "POST";
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  const res = await fetch(url, init);
  const text = await res.text();
  let parsed: Record<string, unknown> = {};
  try {
    parsed = text ? (JSON.parse(text) as Record<string, unknown>) : {};
  } catch {
    parsed = {};
  }
  if (!res.ok) {
    const err = parsed.error as { message?: string; code?: string } | undefined;
    // Seamlessly recover ephemeral session token if local server restarted while tab stayed open
    if (
      needsAuth &&
      !retriedAuth &&
      res.status === 403 &&
      (err?.code === "invalid_token" || err?.code === "missing_token")
    ) {
      sessionToken = "";
      await bootstrapSession(true);
      return requestJson<T>(url, options, true);
    }
    throw new Error(err?.message || err?.code || `Request failed (${res.status})`);
  }
  return parsed as T;
}

export const api = {
  snapshot: () => requestJson<SnapshotResponse>("/api/snapshot"),
  tunnel: () => requestJson<TunnelStatus>("/api/tunnel", { auth: true }),
  threads: (params: {
    query?: string;
    cwd?: string;
    state?: string;
    include_archived?: boolean;
    limit?: number;
  }) => {
    const q = new URLSearchParams();
    if (params.query?.trim()) q.set("query", params.query.trim());
    if (params.cwd) q.set("cwd", params.cwd);
    if (params.state) q.set("state", params.state);
    if (params.include_archived) q.set("include_archived", "1");
    if (params.limit) q.set("limit", String(params.limit));
    const qs = q.toString();
    return requestJson<{ threads: ThreadSummary[]; repos: RepoFilterItem[] }>(
      `/api/threads${qs ? `?${qs}` : ""}`,
      { auth: true },
    );
  },
  threadDetail: (threadId: string, messagesLimit = 120) =>
    requestJson<ThreadDetail>(
      `/api/threads/${encodeURIComponent(threadId)}?messages_limit=${messagesLimit}`,
      { auth: true },
    ),
  artifactPreview: (artifactId: string, offset = 0, maxChars = 60000) =>
    requestJson<ArtifactPreview>(
      `/api/artifacts/${encodeURIComponent(artifactId)}?offset=${offset}&max_chars=${maxChars}`,
      { auth: true },
    ),
  inbox: (status: "pending" | "resolved" | "all") =>
    requestJson<{ inbox: InboxTicket[]; status: string }>(`/api/inbox?status=${status}`, { auth: true }),
  xray: (jobId: string) => requestJson<JobXrayResponse>(`/api/jobs/${encodeURIComponent(jobId)}/xray`),
  lineage: (jobId: string) => requestJson<JobLineageResponse>(`/api/jobs/${encodeURIComponent(jobId)}/lineage`),
  telemetry: (days: "7" | "30" | "90" | "all", backend?: string) => {
    const q = new URLSearchParams({ days });
    if (backend) q.set("backend", backend);
    return requestJson<TelemetryResponse>(`/api/telemetry?${q.toString()}`);
  },
  archiveThread: (threadId: string, archived: boolean) =>
    requestJson(`/api/threads/${encodeURIComponent(threadId)}/archive`, { body: { archived } }),
  setThreadState: (threadId: string, state: "open" | "closed") =>
    requestJson(`/api/threads/${encodeURIComponent(threadId)}/state`, { body: { state } }),
  closeAndArchiveThread: (threadId: string) =>
    requestJson(`/api/threads/${encodeURIComponent(threadId)}/close-archive`, { body: {} }),
  pruneThreads: (params: { older_than_days: number; cwd?: string; dry_run?: boolean; close?: boolean }) =>
    requestJson<ThreadPruneResult>("/api/threads/prune", { body: params }),
  approveTicket: (approvalId: string, note: string) =>
    requestJson(`/api/approvals/${encodeURIComponent(approvalId)}/approve`, { body: { note } }),
  rejectTicket: (approvalId: string, reason: string) =>
    requestJson(`/api/approvals/${encodeURIComponent(approvalId)}/reject`, { body: { reason } }),
  resolveDecision: (decisionId: string, decision: string, rationale: string, must_preserve: string[]) =>
    requestJson(`/api/decisions/${encodeURIComponent(decisionId)}/resolve`, {
      body: { decision, rationale, must_preserve },
    }),
  applyJob: (jobId: string) =>
    requestJson(`/api/jobs/${encodeURIComponent(jobId)}/apply`, { body: { confirm: true } }),
  revertJob: (jobId: string) =>
    requestJson(`/api/jobs/${encodeURIComponent(jobId)}/revert`, { body: { confirm: true } }),
  createAnnotation: (
    jobId: string,
    payload: {
      path: string;
      side: AnnotationSide;
      line: number;
      severity: AnnotationSeverity;
      behavior_tag?: string;
      comment: string;
      line_excerpt?: string;
    },
  ) =>
    requestJson<{ ok: boolean; annotation: DiffAnnotation }>(
      `/api/jobs/${encodeURIComponent(jobId)}/annotations`,
      { body: payload },
    ),
  deleteAnnotation: (jobId: string, annotationId: string) =>
    requestJson<{ ok: boolean; annotation_id: string }>(
      `/api/jobs/${encodeURIComponent(jobId)}/annotations/delete`,
      { body: { annotation_id: annotationId } },
    ),
  submitAnnotationRework: (
    jobId: string,
    payload: { annotation_ids?: string[]; summary?: string; thread_id?: string },
  ) =>
    requestJson<SubmitReworkResult>(
      `/api/jobs/${encodeURIComponent(jobId)}/annotations/submit-rework`,
      { body: payload },
    ),
};
