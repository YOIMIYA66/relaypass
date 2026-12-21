export type Locale = "zh" | "en";
export type ThemeMode = "system" | "light" | "dark";
export type ViewKey = "threads" | "inbox" | "xray" | "lineage" | "telemetry";

export interface TunnelRoot {
  path: string;
  name: string;
  exists: boolean;
}

export interface TunnelStatus {
  configured: boolean;
  ready: boolean;
  pid_alive: boolean | null;
  task: string;
  roots: TunnelRoot[];
  roots_valid: boolean;
}

export interface RepoFilterItem {
  path: string;
  name: string;
}

export interface ThreadSummary {
  thread_id: string;
  title: string;
  goal: string;
  state: string;
  cwd: string | null;
  repo_name: string;
  job_id: string | null;
  created_at: string;
  updated_at: string;
  archived: boolean;
  archived_at: string | null;
  messages_count: number;
  artifacts_count: number;
  pending_decisions: number;
  pending_approvals: number;
}

export interface ThreadPruneItem {
  thread_id: string;
  title: string;
  state: string;
  cwd: string | null;
  updated_at: string;
}

export interface ThreadPruneResult {
  ok: boolean;
  dry_run: boolean;
  older_than_days: number;
  close: boolean;
  cutoff: string;
  count: number;
  threads: ThreadPruneItem[];
}

export interface HubMessage {
  message_id: string;
  seq: number;
  thread_id: string;
  sender: string;
  recipient: string | null;
  role: string;
  kind: string;
  body: string;
  artifact_refs: string[];
  created_at: string;
}

export interface ArtifactMeta {
  artifact_id: string;
  thread_id: string;
  kind: string;
  name: string;
  encoding: string;
  mime_type: string;
  size_bytes: number;
  sha256: string;
  summary: string;
  created_by: string;
  created_at: string;
}

export interface ArtifactPreview extends ArtifactMeta {
  content: string;
  offset: number;
  next_offset: number;
  truncated: boolean;
  sha256_verified: boolean;
  preview_available: boolean;
  redacted: boolean;
}

export interface DecisionRecord {
  decision_id: string;
  thread_id: string;
  job_id: string | null;
  status: string;
  question: string;
  options: string[];
  context_packet: string;
  diff_excerpt: string;
  requested_by: string;
  decision: string | null;
  rationale: string | null;
  must_preserve: string[];
  decided_by: string | null;
  created_at: string;
  resolved_at: string | null;
}

export interface ApprovalRecord {
  approval_id: string;
  thread_id: string | null;
  job_id: string | null;
  action: string;
  status: string;
  requested_by: string;
  summary: string;
  decision_note: string | null;
  decided_by: string | null;
  created_at: string;
  decided_at: string | null;
}

export interface ExternalReviewRecord {
  review_id: string;
  thread_id: string | null;
  job_id: string;
  verdict: string;
  reviewer: string;
  summary: string;
  findings: string[];
  blocking_findings: string[];
  must_preserve: string[];
  body: string;
  created_at: string;
}

export interface ThreadDetail extends ThreadSummary {
  created_by: string;
  must_preserve: string[];
  exec_state: string | null;
  external_reviews: number;
  active_reservations: number;
  decisions: DecisionRecord[];
  approvals: ApprovalRecord[];
  reviews: ExternalReviewRecord[];
  messages: HubMessage[];
  artifacts: ArtifactMeta[];
  next_cursor: number;
  wakeup_prompt: string;
}

export interface InboxTicket {
  kind: "approval" | "decision";
  id: string;
  status: string;
  thread_id: string | null;
  job_id: string | null;
  title: string;
  requested_by: string;
  created_at: string;
  action?: string;
  options?: string[];
  context_packet?: string;
  diff_excerpt?: string;
  must_preserve?: string[];
  decision?: string | null;
  decision_note?: string | null;
  rationale?: string | null;
  decided_by?: string | null;
  resolved_at?: string | null;
  decided_at?: string | null;
}

export interface SnapshotJob {
  job_id: string;
  state: string;
  backend?: string;
  model?: string;
  task?: string;
  cwd?: string;
  use_worktree?: boolean;
  touched_files?: string[];
  gate_passed?: boolean | null;
  gate_details?: string;
  diff_excerpt?: string;
  diff_truncated?: boolean;
  created_at?: string;
  updated_at?: string;
  worker_alive?: boolean | null;
}

export interface SnapshotResponse {
  jobs: SnapshotJob[];
  inbox: InboxTicket[];
  threads: ThreadSummary[];
  pending_decisions: DecisionRecord[];
  pending_approvals: ApprovalRecord[];
  external_reviews: ExternalReviewRecord[];
}

export interface DiffLine {
  kind: "add" | "del" | "ctx" | "context" | "meta";
  text: string;
}

export interface DiffHunk {
  header: string;
  lines: DiffLine[];
}

export interface XrayFile {
  path: string;
  old_path: string;
  status: string;
  scope: "allowed" | "out-of-scope" | "denied";
  added: number;
  removed: number;
  hunks: DiffHunk[];
}

export type AnnotationSeverity = "P0" | "P1" | "P2" | "P3";
export type AnnotationSide = "new" | "old";

export interface DiffAnnotation {
  annotation_id: string;
  job_id: string;
  path: string;
  side: AnnotationSide;
  line: number;
  severity: AnnotationSeverity;
  behavior_tag: string;
  comment: string;
  line_excerpt: string;
  status: "open" | "submitted" | "resolved";
  author: string;
  submitted_review_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface SubmitReworkResult {
  ok: boolean;
  review_id: string;
  submitted_count: number;
  blocking_findings: string[];
  advisory_findings: string[];
  rework_prompt: string;
}

export interface JobXrayResponse {
  job_id: string;
  state: string;
  gate_state: string;
  gate_details: {
    recorded: unknown;
    allow_globs: string[];
    deny_globs: string[];
    violations: string[];
    block_secrets: boolean;
    secret_findings: string[];
    git_config_drift: string[];
    head_before: string;
    head_after: string;
  };
  verify: Record<string, unknown> | null;
  reviews: {
    blocking: string[];
    advisory: string[];
  };
  overlaps: Record<string, string[]>;
  files: XrayFile[];
  truncated: boolean;
  file_count: number;
  annotations?: DiffAnnotation[];
}

export interface LineageStage {
  round: number | null;
  kind: string;
  review_group?: number | null;
  timestamp: string;
  backend: string;
  model: string;
  duration_ms: number | null;
  status: string;
  resumed_session: boolean;
  warm_rereview: boolean;
  gate_passed: boolean | null;
  gate_violations: string[];
  verify_passed: boolean | null;
  verification: string;
  blocking: string[];
  advisory: string[];
  summary: string;
}

export interface JobLineageResponse {
  job_id: string;
  summary: {
    total_rounds: number;
    rework_rounds: number;
    first_pass: boolean | null;
    final_state: string;
    external_reviews_count: number;
  };
  must_preserve: string[];
  timeline: LineageStage[];
  truncated: boolean;
}

export interface TelemetryBackendRow {
  backend: string;
  jobs: number | null;
  rounds: number | null;
  gate_pass_rate: number | null;
  avg_duration_ms: number | null;
  total_credits: number | null;
  total_cost_usd: number | null;
  models: string[];
}

export interface TelemetryResponse {
  window_days: number | null;
  generated_at: string;
  summary: {
    total_jobs: number | null;
    total_rounds: number | null;
    first_pass_rate: number | null;
    gate_pass_rate: number | null;
    rework_rate: number | null;
    avg_duration_ms: number | null;
    median_duration_ms: number | null;
    total_credits: number | null;
    total_cost_usd: number | null;
    states: Record<string, number>;
  };
  gate_rejections: Array<{ category: string; count: number; percentage: number }>;
  backends: TelemetryBackendRow[];
  truncated: boolean;
}
