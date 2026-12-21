import type { Locale } from "./types";

const zh = {
  brandSub: "本地多智能体协作工作台",
  navThreads: "协作线程",
  navInbox: "待办收件箱",
  navXray: "门禁透视",
  navLineage: "返工血缘",
  navTelemetry: "遥测统计",
  cmdTrigger: "搜索 / 跳转",
  sseLive: "实时同步",
  sseOffline: "重连中",
  refresh: "刷新",
  themeSystem: "跟随系统",
  themeLight: "浅色",
  themeDark: "深色",
  themeSwitchLabel: "主题模式",
  localeSwitchLabel: "界面语言",
  tunnelDockTitle: "私有隧道与授权仓库",
  tunnelOnline: "在线就绪",
  tunnelConfigured: "已配置未运行",
  tunnelOffline: "未配置",
  tunnelTask: "后台任务",
  tunnelRoots: "授权目录",
  tunnelNoRoots: "暂无授权目录",
  allRepos: "全部仓库",
  allStates: "全部状态",
  resetFilters: "重置筛选",
  clearSearch: "清空搜索",
  searchThreadsPlaceholder: "按标题、目标、ID 或消息内容检索…",
  showArchived: "显示已归档",
  untitledThread: "未命名线程",
  noThreads: "当前筛选条件下没有协作线程",
  noThreadsHint: "可通过 MCP 或 CLI 创建线程，或重置筛选条件查看全部协作。",
  selectThread: "从左侧选择一条协作线程以查看消息、产物与唤醒指令。",
  copyWakeup: "复制唤醒话术",
  copied: "已复制",
  closeThread: "关闭线程",
  reopenThread: "重新打开",
  archiveThread: "归档",
  restoreThread: "取消归档",
  closeAndArchive: "关闭并归档",
  archiveStale: "清理过期",
  archiveStaleHint: "仅软归档无待决决策、无待审批且无运行中任务的线程（随时可恢复）。",
  archiveStaleEmpty: "当前条件下没有可归档的过期线程。",
  archiveStaleChecking: "正在统计…",
  archiveStaleCancel: "取消",
  tabMessages: "协作消息",
  tabArtifacts: "结构化产物",
  tabTickets: "关联单据",
  mustPreserve: "必须保留约束",
  noMessages: "暂无消息记录",
  noArtifacts: "暂无结构化产物",
  noTickets: "暂无关联决策、审批或外部审查",
  shaVerified: "SHA-256 已校验",
  redactedBadge: "已脱敏预览",
  binaryMetaOnly: "二进制产物仅显示已校验元信息，请通过 CLI `relaypass hub artifact-get --out` 获取原始字节。",
  truncatedPreview: "内容已按预览上限截断",
  diffUnified: "统一视图",
  diffSplit: "双栏对比",
  inboxPending: "待处理",
  inboxResolved: "已处理",
  inboxAll: "全部",
  noInbox: "当前分类下没有待决或审批单据",
  selectTicket: "选择左侧单据查看上下文、Diff 摘录与决策操作。",
  approvalKind: "审批",
  decisionKind: "决策",
  approveBtn: "批准执行",
  rejectBtn: "驳回",
  resolveBtn: "提交决策",
  notePlaceholder: "填写审批备注或驳回原因（可选）…",
  decisionPlaceholder: "输入最终决策或点击上方候选方案…",
  rationalePlaceholder: "补充决策依据或背景说明（可选）…",
  preservePlaceholder: "每行一条必须保留的约束（可选）…",
  fieldNoteLabel: "审批备注 / 驳回原因",
  fieldDecisionLabel: "最终决策",
  fieldRationaleLabel: "决策依据",
  fieldPreserveLabel: "新增 must_preserve 约束",
  optionalTag: "可选",
  copyDiff: "复制 Diff",
  contextPacket: "上下文数据包",
  diffExcerpt: "Diff 摘录",
  decidedBy: "处理人",
  decisionResult: "结论",
  noJobs: "暂无本地任务记录",
  noJobsHint: "通过 CLI 或 MCP 派发任务后，此处将呈现门禁透视、补丁 Diff 与返工血缘。",
  selectJob: "从左侧选择一项任务以查看门禁结果、补丁差异与操作。",
  applyPatch: "应用补丁",
  revertJob: "安全回滚",
  confirmApplyTitle: "确认应用补丁到主工作区",
  confirmApplyBody: "将把该任务隔离 worktree 产出的已校验补丁应用到源仓库，请确认已核对下方门禁与 Diff。",
  confirmRevertTitle: "确认安全回滚该任务改动",
  confirmRevertBody: "仅撤销该任务触达的文件变更，保留其他无关工作区修改。",
  cancel: "取消",
  confirm: "确认执行",
  gatePrefix: "门禁",
  execPrefix: "执行",
  verifyPrefix: "校验",
  gateAllow: "允许范围",
  gateDeny: "禁止范围",
  gateViolations: "门禁违规项",
  overlapsTitle: "跨任务补丁重叠预警",
  blockingFindings: "阻塞项",
  advisoryFindings: "建议项",
  blockingTag: "阻塞",
  filesChanged: "变更文件",
  noPatchFiles: "该任务暂无可展示的补丁文件。",
  lineageTotalRounds: "总轮次",
  lineageRework: "返工轮次",
  lineageFirstPass: "一次通过",
  lineageExternalReviews: "外部审查",
  lineageFinalState: "当前状态",
  lineageDagTitle: "执行拓扑",
  lineageParallelReview: "并行复核",
  warmRereview: "热复审",
  resumedSession: "复用会话",
  yes: "是",
  no: "否",
  unknown: "待定",
  telemetryWindow7: "近 7 天",
  telemetryWindow30: "近 30 天",
  telemetryWindow90: "近 90 天",
  telemetryWindowAll: "全部",
  allBackends: "全部后端",
  kpiJobs: "任务总数",
  kpiFirstPass: "一次通过率",
  kpiGatePass: "门禁通过率",
  kpiRework: "返工率",
  kpiMedianDur: "中位耗时",
  kpiAvgDur: "平均耗时",
  kpiCredits: "累计 Credits",
  kpiCost: "累计费用",
  stateDistribution: "任务状态分布",
  topGateRejections: "高频门禁拦截",
  noGateRejections: "当前统计窗口内无门禁拦截记录",
  backendBreakdown: "各后端执行明细",
  colBackend: "后端",
  colModels: "模型",
  colJobs: "任务数",
  colRounds: "轮次",
  colGateRate: "门禁通过率",
  colAvgDur: "平均耗时",
  colSpend: "Credits / 费用",
  noTelemetry: "当前时间窗口内尚无任务遥测数据",
  cmdTitle: "快捷命令面板",
  cmdPlaceholder: "输入视图名、线程标题、任务 ID 或切换主题/语言…",
  cmdNoMatch: "未找到匹配项",
  cmdViews: "切换视图",
  cmdActions: "界面偏好",
  cmdThreads: "协作线程",
  cmdJobs: "本地任务",
  cmdSubHub: "协作中心",
  cmdSubInbox: "决策与审批",
  cmdSubXray: "门禁与 Diff",
  cmdSubLineage: "返工时间线",
  cmdSubTelemetry: "效率与消耗",
  close: "关闭",
  actionSuccess: "操作已完成",
  linkedJob: "跳转任务",
  externalReviewVerdict: "外部审查",
  archivedTag: "已归档",
  openArtifactHint: "点击查看产物",
  attnTitle: "待关注",
  attnDecision: "待决",
  attnApproval: "待批",
  attnFailure: "失败",
  attnReview: "待审",
  attnDead: "进程离线",
  activeWorkersTitle: "运行中",
  staleBadge: "缓存快照",
  staleHint: "最近一次刷新失败，当前保留上一次成功的数据",
  evidenceUncited: "未引用证据",
  evidenceUncitedHint: "未检测到 job_id、artifact_id、seq 或文件路径引用",
  evidenceUnverified: "待核验",
  evidenceUnverifiedHint: "以下引用未在当前已知记录或变更文件中匹配到",
  annotHint: "点击代码行号添加行内批注",
  annotAdd: "添加批注",
  annotSave: "保存批注",
  annotDelete: "删除批注",
  annotPlaceholder: "描述此处问题或要求返工的修改点（Ctrl/Cmd+Enter 保存）…",
  annotTagNone: "行为标签（可选）",
  annotTagGateBypass: "绕过门禁 (gate_bypass)",
  annotTagScopeCreep: "超出范围 (scope_creep)",
  annotTagMissingValidation: "缺少校验 (missing_validation)",
  annotTagSecurityBoundary: "安全边界 (security_boundary)",
  annotTagRegression: "引入回归 (regression)",
  annotTagOther: "其他 (other)",
  annotOpenStatus: "待提交",
  annotSubmittedStatus: "已提交返工",
  annotBarTitle: "行内批注与返工",
  annotSummaryPlaceholder: "返工总说明（可选，将附带在 CHANGES_REQUESTED 审查摘要中）…",
  annotSubmitRework: "提交阻塞项返工",
  annotReworkSubmitted: "已写入返工审查",
  annotCopyPrompt: "复制返工指令",
  annotAdvisoryOnlyNote: "本次提交均为 P3 建议项，已记入审查记录，无需触发阻塞返工。",
  annotDisabledRunning: "任务运行中，暂不可提交返工",
  annotDisabledTerminal: "任务已终态（accepted/reverted/cancelled），不可提交返工",
  annotUnanchored: "其他未定位到当前代码块的批注",
} as const;

export type I18nKey = keyof typeof zh;

const en: Record<I18nKey, string> = {
  brandSub: "Multi-agent control plane",
  navThreads: "Threads",
  navInbox: "Inbox",
  navXray: "Gate X-Ray",
  navLineage: "Lineage",
  navTelemetry: "Telemetry",
  cmdTrigger: "Search / Jump",
  sseLive: "Live Sync",
  sseOffline: "Reconnecting",
  refresh: "Refresh",
  themeSystem: "System",
  themeLight: "Light",
  themeDark: "Dark",
  themeSwitchLabel: "Theme",
  localeSwitchLabel: "Language",
  tunnelDockTitle: "Private Tunnel & Roots",
  tunnelOnline: "Online & Ready",
  tunnelConfigured: "Configured (Idle)",
  tunnelOffline: "Not Configured",
  tunnelTask: "Daemon Task",
  tunnelRoots: "Authorized Roots",
  tunnelNoRoots: "No authorized directories",
  allRepos: "All repos",
  allStates: "All states",
  resetFilters: "Reset filters",
  clearSearch: "Clear search",
  searchThreadsPlaceholder: "Search title, goal, ID, or messages…",
  showArchived: "Show archived",
  untitledThread: "Untitled thread",
  noThreads: "No collaboration threads match this filter",
  noThreadsHint: "Create a thread via MCP or CLI, or reset filters to inspect history.",
  selectThread: "Select a collaboration thread on the left to inspect messages, artifacts, and wake-up prompt.",
  copyWakeup: "Copy Wake-Up Prompt",
  copied: "Copied",
  closeThread: "Close",
  reopenThread: "Reopen",
  archiveThread: "Archive",
  restoreThread: "Unarchive",
  closeAndArchive: "Close & archive",
  archiveStale: "Archive stale",
  archiveStaleHint: "Soft-archives threads with no pending decisions, approvals, or active jobs (reversible).",
  archiveStaleEmpty: "No stale threads match this filter.",
  archiveStaleChecking: "Checking…",
  archiveStaleCancel: "Cancel",
  tabMessages: "Messages",
  tabArtifacts: "Artifacts",
  tabTickets: "Tickets",
  mustPreserve: "Must Preserve",
  noMessages: "No messages yet",
  noArtifacts: "No artifacts published",
  noTickets: "No linked decisions, approvals, or external reviews",
  shaVerified: "SHA-256 Verified",
  redactedBadge: "Redacted Preview",
  binaryMetaOnly: "Binary base64 artifacts expose verified metadata only. Use `relaypass hub artifact-get --out` for exact bytes.",
  truncatedPreview: "Preview truncated at display limit",
  diffUnified: "Unified",
  diffSplit: "Split",
  inboxPending: "Pending",
  inboxResolved: "Resolved",
  inboxAll: "All",
  noInbox: "No decisions or approvals in this view",
  selectTicket: "Select a ticket on the left to review context, diff excerpt, and act.",
  approvalKind: "Approval",
  decisionKind: "Decision",
  approveBtn: "Approve",
  rejectBtn: "Reject",
  resolveBtn: "Resolve Decision",
  notePlaceholder: "Approval note or rejection reason (optional)…",
  decisionPlaceholder: "Enter decision or pick an option above…",
  rationalePlaceholder: "Add rationale or background context (optional)…",
  preservePlaceholder: "One invariant per line (optional)…",
  fieldNoteLabel: "Approval note / rejection reason",
  fieldDecisionLabel: "Final decision",
  fieldRationaleLabel: "Rationale",
  fieldPreserveLabel: "Additional must_preserve constraints",
  optionalTag: "Optional",
  copyDiff: "Copy diff",
  contextPacket: "Context Packet",
  diffExcerpt: "Diff Excerpt",
  decidedBy: "Decided by",
  decisionResult: "Outcome",
  noJobs: "No local jobs recorded",
  noJobsHint: "Dispatch work via CLI or MCP to inspect gates, patch diffs, and rework lineage here.",
  selectJob: "Select a job on the left to inspect gate evidence, patch diff, and actions.",
  applyPatch: "Apply Patch",
  revertJob: "Safe Revert",
  confirmApplyTitle: "Apply Verified Patch to Source Repo",
  confirmApplyBody: "This applies the isolated worktree patch to the target checkout. Confirm you have inspected gate status and diff lines.",
  confirmRevertTitle: "Safely Revert Job Changes",
  confirmRevertBody: "Reverts only the files touched by this job while preserving unrelated working-tree edits.",
  cancel: "Cancel",
  confirm: "Confirm",
  gatePrefix: "Gate",
  execPrefix: "Exec",
  verifyPrefix: "Verify",
  gateAllow: "Allow Globs",
  gateDeny: "Deny Globs",
  gateViolations: "Gate Violations",
  overlapsTitle: "Cross-Job Patch Overlap Warning",
  blockingFindings: "Blocking Findings",
  advisoryFindings: "Advisory Findings",
  blockingTag: "Blocking",
  filesChanged: "Changed Files",
  noPatchFiles: "No patch files recorded for this job.",
  lineageTotalRounds: "Total Rounds",
  lineageRework: "Rework Rounds",
  lineageFirstPass: "First-Pass",
  lineageExternalReviews: "External Reviews",
  lineageFinalState: "Final State",
  lineageDagTitle: "Execution Graph",
  lineageParallelReview: "Parallel Review",
  warmRereview: "Warm Re-Review",
  resumedSession: "Resumed",
  yes: "Yes",
  no: "No",
  unknown: "Pending",
  telemetryWindow7: "7d",
  telemetryWindow30: "30d",
  telemetryWindow90: "90d",
  telemetryWindowAll: "All",
  allBackends: "All backends",
  kpiJobs: "Total Jobs",
  kpiFirstPass: "First-Pass Rate",
  kpiGatePass: "Gate Pass Rate",
  kpiRework: "Rework Rate",
  kpiMedianDur: "Median Duration",
  kpiAvgDur: "Avg Duration",
  kpiCredits: "Total Credits",
  kpiCost: "Total Cost",
  stateDistribution: "Job State Distribution",
  topGateRejections: "Top Gate Rejections",
  noGateRejections: "No gate violations in this window",
  backendBreakdown: "Backend Breakdown",
  colBackend: "Backend",
  colModels: "Models",
  colJobs: "Jobs",
  colRounds: "Rounds",
  colGateRate: "Gate Pass",
  colAvgDur: "Avg Duration",
  colSpend: "Credits / Cost",
  noTelemetry: "No job telemetry recorded in this time window",
  cmdTitle: "Command Palette",
  cmdPlaceholder: "Jump to view, thread, job, or toggle theme / language…",
  cmdNoMatch: "No matching items",
  cmdViews: "Views",
  cmdActions: "Preferences",
  cmdThreads: "Threads",
  cmdJobs: "Jobs",
  cmdSubHub: "Collaboration Hub",
  cmdSubInbox: "Decisions & Approvals",
  cmdSubXray: "Diffs & Gates",
  cmdSubLineage: "Rework Timeline",
  cmdSubTelemetry: "Metrics & Spend",
  close: "Close",
  actionSuccess: "Action completed",
  linkedJob: "Open Job",
  externalReviewVerdict: "External Review",
  archivedTag: "Archived",
  openArtifactHint: "Click to preview artifact",
  attnTitle: "Attention",
  attnDecision: "Decision",
  attnApproval: "Approval",
  attnFailure: "Failed",
  attnReview: "Review",
  attnDead: "Worker Lost",
  activeWorkersTitle: "Active Workers",
  staleBadge: "Stale",
  staleHint: "Last refresh failed; displaying the last good snapshot",
  evidenceUncited: "Uncited",
  evidenceUncitedHint: "No job_id, artifact_id, seq, or file path reference detected",
  evidenceUnverified: "Unverified",
  evidenceUnverifiedHint: "Referenced item not found in current records or diff",
  annotHint: "Click a line number to add an inline annotation",
  annotAdd: "Annotate line",
  annotSave: "Save Note",
  annotDelete: "Delete annotation",
  annotPlaceholder: "Describe the defect or requested fix (Ctrl/Cmd+Enter to save)…",
  annotTagNone: "Behavior tag (optional)",
  annotTagGateBypass: "Gate bypass (gate_bypass)",
  annotTagScopeCreep: "Scope creep (scope_creep)",
  annotTagMissingValidation: "Missing validation (missing_validation)",
  annotTagSecurityBoundary: "Security boundary (security_boundary)",
  annotTagRegression: "Regression (regression)",
  annotTagOther: "Other (other)",
  annotOpenStatus: "Open",
  annotSubmittedStatus: "Submitted",
  annotBarTitle: "Inline Annotations & Rework",
  annotSummaryPlaceholder: "Optional review summary for CHANGES_REQUESTED…",
  annotSubmitRework: "Submit Blocking Rework",
  annotReworkSubmitted: "Rework Review Recorded",
  annotCopyPrompt: "Copy Rework Prompt",
  annotAdvisoryOnlyNote: "All submitted annotations are P3 advisory; review recorded without a blocking rework prompt.",
  annotDisabledRunning: "Cannot submit rework while the job is active",
  annotDisabledTerminal: "Cannot submit rework on a terminal job (accepted/reverted/cancelled)",
  annotUnanchored: "Annotations outside displayed hunks",
};

const STATE_LABELS: Record<Locale, Record<string, string>> = {
  zh: {
    open: "进行中",
    planning: "规划中",
    needs_context: "待补上下文",
    waiting_decision: "待决策",
    waiting_approval: "待审批",
    needs_revision: "待返工",
    approved: "已批准",
    closed: "已关闭",
    queued: "排队中",
    running: "执行中",
    completed: "已完成",
    accepted: "已验收",
    applied: "已应用",
    ready_for_final_review: "待终审",
    awaiting_review: "待复核",
    failed: "失败",
    cancelled: "已取消",
    reverted: "已回滚",
    pass: "通过",
    passed: "已通过",
    fail: "拦截",
    gate_passed: "门禁通过",
    gate_failed: "门禁拦截",
    verify_passed: "校验通过",
    verify_failed: "校验失败",
    review_failed: "复核未通过",
    pending: "待处理",
    resolved: "已解决",
    rejected: "已驳回",
    changes_requested: "需修改",
    blocked: "已阻塞",
    error: "异常",
    unknown: "未知",
    unavailable: "不可用",
    allowed: "允许范围",
    denied: "禁止范围",
    "out-of-scope": "超出范围",
  },
  en: {
    open: "Open",
    planning: "Planning",
    needs_context: "Needs Context",
    waiting_decision: "Waiting Decision",
    waiting_approval: "Waiting Approval",
    needs_revision: "Needs Revision",
    approved: "Approved",
    closed: "Closed",
    queued: "Queued",
    running: "Running",
    completed: "Completed",
    accepted: "Accepted",
    applied: "Applied",
    ready_for_final_review: "Ready for Review",
    awaiting_review: "Awaiting Review",
    failed: "Failed",
    cancelled: "Cancelled",
    reverted: "Reverted",
    pass: "Pass",
    passed: "Passed",
    fail: "Blocked",
    gate_passed: "Gate Passed",
    gate_failed: "Gate Blocked",
    verify_passed: "Verified",
    verify_failed: "Verify Failed",
    review_failed: "Review Failed",
    pending: "Pending",
    resolved: "Resolved",
    rejected: "Rejected",
    changes_requested: "Changes Requested",
    blocked: "Blocked",
    error: "Error",
    unknown: "Unknown",
    unavailable: "Unavailable",
    allowed: "Allowed",
    denied: "Denied",
    "out-of-scope": "Out of Scope",
  },
};

const ROLE_KIND_LABELS: Record<Locale, Record<string, string>> = {
  zh: {
    worker: "执行",
    coordinator: "协调者",
    orchestrator: "编排器",
    planner: "规划者",
    executor: "执行器",
    agent: "智能体",
    assistant: "助手",
    user: "用户",
    reviewer: "复核",
    rereview: "二审",
    external_review: "外部审查",
    architect: "架构师",
    implementer: "实现者",
    operator: "操作员",
    human: "人工",
    system: "系统",
    note: "说明",
    patch: "补丁",
    plan: "方案",
    report: "报告",
    log: "日志",
    summary: "摘要",
    decision: "决策",
    approval: "审批",
    review: "审查",
    message: "消息",
    artifact: "产物",
    apply: "应用补丁",
    revert: "回滚补丁",
    fix: "返工修复",
    start: "首轮执行",
    reply: "续轮回复",
    text: "文本",
    json: "JSON",
    diff: "差异",
  },
  en: {
    worker: "Worker",
    coordinator: "Coordinator",
    orchestrator: "Orchestrator",
    planner: "Planner",
    executor: "Executor",
    agent: "Agent",
    assistant: "Assistant",
    user: "User",
    reviewer: "Reviewer",
    rereview: "Re-Review",
    external_review: "External Review",
    architect: "Architect",
    implementer: "Implementer",
    operator: "Operator",
    human: "Human",
    system: "System",
    note: "Note",
    patch: "Patch",
    plan: "Plan",
    report: "Report",
    log: "Log",
    summary: "Summary",
    decision: "Decision",
    approval: "Approval",
    review: "Review",
    message: "Message",
    artifact: "Artifact",
    apply: "Apply Patch",
    revert: "Revert Patch",
    fix: "Fix",
    start: "Start",
    reply: "Reply",
    text: "Text",
    json: "JSON",
    diff: "Diff",
  },
};

function humanizeFallback(raw: string): string {
  return raw
    .replace(/[_-]+/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

export function translateState(locale: Locale, raw: string | null | undefined): string {
  if (!raw) return "—";
  const key = raw.trim().toLowerCase();
  return STATE_LABELS[locale][key] ?? (locale === "en" ? humanizeFallback(raw) : raw);
}

export function translateTag(locale: Locale, raw: string | null | undefined): string {
  if (!raw) return "—";
  const key = raw.trim().toLowerCase();
  return ROLE_KIND_LABELS[locale][key] ?? STATE_LABELS[locale][key] ?? (locale === "en" ? humanizeFallback(raw) : raw);
}

export interface Translator {
  (key: I18nKey): string;
  locale: Locale;
  state: (raw: string | null | undefined) => string;
  tag: (raw: string | null | undefined) => string;
  num: (value: number | null | undefined, maxFractionDigits?: number) => string;
  rounds: (count: number) => string;
  credits: (value: number | null | undefined) => string;
  cost: (value: number | null | undefined) => string;
  stuck: (minutes: number) => string;
  elapsed: (minutes: number | null) => string;
  pruneMatched: (count: number) => string;
  pruneDone: (count: number) => string;
  pruneMore: (count: number) => string;
  annotCounts: (open: number, blocking: number, advisory: number) => string;
}

export function createTranslator(locale: Locale): Translator {
  const dict = locale === "zh" ? zh : en;
  const intlTag = locale === "zh" ? "zh-CN" : "en-US";
  const fn = ((key: I18nKey): string => dict[key]) as Translator;
  fn.locale = locale;
  fn.state = (raw) => translateState(locale, raw);
  fn.tag = (raw) => translateTag(locale, raw);
  fn.num = (value, maxFractionDigits = 2) => {
    if (value === null || value === undefined || !Number.isFinite(value)) return "—";
    return new Intl.NumberFormat(intlTag, { maximumFractionDigits: maxFractionDigits }).format(value);
  };
  fn.rounds = (count) => {
    const safe = Number.isFinite(count) ? count : 0;
    const formatted = fn.num(safe, 0);
    if (locale === "zh") return `${formatted} 轮`;
    return `${formatted} ${safe === 1 ? "round" : "rounds"}`;
  };
  fn.credits = (value) => {
    if (value === null || value === undefined || !Number.isFinite(value)) return "—";
    const formatted = fn.num(value, 2);
    return locale === "zh" ? `${formatted} 积分` : `${formatted} cr`;
  };
  fn.cost = (value) => {
    if (value === null || value === undefined || !Number.isFinite(value)) return "—";
    return `$${value.toFixed(4)}`;
  };
  fn.stuck = (minutes) => {
    const m = Math.max(0, Math.floor(minutes));
    if (m >= 60) {
      const h = Math.floor(m / 60);
      const rem = m % 60;
      const dur = rem > 0 ? `${h}h${rem}m` : `${h}h`;
      return locale === "zh" ? `停滞 ${dur}` : `Stuck ${dur}`;
    }
    return locale === "zh" ? `停滞 ${m}m` : `Stuck ${m}m`;
  };
  fn.elapsed = (minutes) => {
    if (minutes === null || minutes === undefined || !Number.isFinite(minutes)) return "—";
    const m = Math.max(0, Math.floor(minutes));
    if (m >= 60) {
      const h = Math.floor(m / 60);
      const rem = m % 60;
      return rem > 0 ? `${h}h${rem}m` : `${h}h`;
    }
    return `${m}m`;
  };
  fn.pruneMatched = (count) =>
    locale === "zh" ? `将关闭并归档 ${count} 条过期线程` : `${count} stale thread${count === 1 ? "" : "s"} ready to archive`;
  fn.pruneDone = (count) =>
    locale === "zh" ? `已关闭并归档 ${count} 条线程` : `Closed & archived ${count} thread${count === 1 ? "" : "s"}`;
  fn.pruneMore = (count) => (locale === "zh" ? `另有 ${count} 条…` : `+${count} more…`);
  fn.annotCounts = (open, blocking, advisory) =>
    locale === "zh"
      ? `${open} 条待提交（${blocking} 阻塞 / ${advisory} 建议）`
      : `${open} open (${blocking} blocking / ${advisory} advisory)`;
  return fn;
}

export function detectInitialLocale(): Locale {
  try {
    const saved = window.localStorage.getItem("relaypass.ui.locale");
    if (saved === "zh" || saved === "en") return saved;
  } catch {
    // ignore storage errors
  }
  return navigator.language.toLowerCase().startsWith("zh") ? "zh" : "en";
}

export function formatDuration(ms: number | null | undefined, locale: Locale = "en"): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms) || ms < 0) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const sec = ms / 1000;
  if (sec < 60) return locale === "zh" ? `${sec.toFixed(1)} 秒` : `${sec.toFixed(1)}s`;
  const min = Math.floor(sec / 60);
  const rem = Math.round(sec % 60);
  if (min < 60) {
    return locale === "zh" ? `${min} 分 ${rem} 秒` : `${min}m ${rem}s`;
  }
  const hrs = Math.floor(min / 60);
  const remMin = min % 60;
  return locale === "zh" ? `${hrs} 时 ${remMin} 分` : `${hrs}h ${remMin}m`;
}

export function formatRate(rate: number | null | undefined): string {
  if (rate === null || rate === undefined || !Number.isFinite(rate)) return "—";
  const pct = Math.max(0, Math.min(100, rate <= 1 ? rate * 100 : rate));
  return `${pct.toFixed(1)}%`;
}

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
}

export function shortTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  try {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime()) || d.getUTCFullYear() <= 1970) return "—";
    const pad = (n: number) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  } catch {
    return iso.slice(0, 19);
  }
}
