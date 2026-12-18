import { useEffect, useMemo, useState } from "react";
import {
  Archive,
  ArchiveRestore,
  ArchiveX,
  Check,
  CheckCircle2,
  Copy,
  ExternalLink,
  FileCode2,
  FolderGit2,
  Lock,
  MessageSquare,
  Package,
  RotateCcw,
  Search,
  ShieldAlert,
  Unlock,
  X,
} from "lucide-react";
import { api } from "../api";
import { getStuckMinutes } from "../attention";
import { AcrylicSelect, type SelectOption } from "../components/AcrylicSelect";
import { Badge, stateTone } from "../components/Badge";
import { DiffViewer } from "../components/DiffViewer";
import { EvidenceBadge } from "../components/EvidenceBadge";
import { SegmentedControl } from "../components/SegmentedControl";
import { ToggleSwitch } from "../components/ToggleSwitch";
import { checkDecisionEvidence, checkFindingEvidence } from "../evidence";
import { formatBytes, shortTime, type Translator } from "../i18n";
import type {
  ArtifactPreview,
  RepoFilterItem,
  SnapshotJob,
  ThreadDetail,
  ThreadPruneResult,
  ThreadSummary,
} from "../types";

const PRUNE_DAY_PRESETS = [1, 3, 7, 14, 30] as const;

const THREAD_STATES = [
  "open",
  "planning",
  "needs_context",
  "waiting_decision",
  "waiting_approval",
  "needs_revision",
  "approved",
  "closed",
] as const;

export function ThreadsView({
  threads,
  repos,
  jobs,
  nowMs,
  selectedId,
  onSelect,
  query,
  onQueryChange,
  cwdFilter,
  onCwdChange,
  stateFilter,
  onStateChange,
  includeArchived,
  onIncludeArchivedChange,
  onJumpJob,
  onRefresh,
  onNotify,
  t,
}: {
  threads: ThreadSummary[];
  repos: RepoFilterItem[];
  jobs?: readonly SnapshotJob[];
  nowMs?: number;
  selectedId: string | null;
  onSelect: (id: string) => void;
  query: string;
  onQueryChange: (v: string) => void;
  cwdFilter: string;
  onCwdChange: (v: string) => void;
  stateFilter: string;
  onStateChange: (v: string) => void;
  includeArchived: boolean;
  onIncludeArchivedChange: (v: boolean) => void;
  onJumpJob: (jobId: string) => void;
  onRefresh: () => void;
  onNotify: (msg: string, isError?: boolean) => void;
  t: Translator;
}) {
  const [detail, setDetail] = useState<ThreadDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [subTab, setSubTab] = useState<"messages" | "artifacts" | "tickets">("messages");
  const [selectedArtifactId, setSelectedArtifactId] = useState<string | null>(null);
  const [artifactPreview, setArtifactPreview] = useState<ArtifactPreview | null>(null);
  const [loadingArtifact, setLoadingArtifact] = useState(false);
  const [copied, setCopied] = useState(false);
  const [busyAction, setBusyAction] = useState(false);
  const [pruneOpen, setPruneOpen] = useState(false);
  const [pruneDays, setPruneDays] = useState<number>(7);
  const [prunePreview, setPrunePreview] = useState<ThreadPruneResult | null>(null);
  const [pruneLoading, setPruneLoading] = useState(false);

  const jobMap = useMemo(() => new Map((jobs ?? []).map((j) => [j.job_id, j])), [jobs]);
  const knownJobIds = useMemo(() => (jobs ? new Set(jobs.map((j) => j.job_id)) : undefined), [jobs]);
  const knownArtifactIds = useMemo(
    () => (detail ? new Set(detail.artifacts.map((a) => a.artifact_id)) : undefined),
    [detail],
  );
  const maxSeq = useMemo(
    () => (detail ? detail.messages.reduce((m, msg) => Math.max(m, msg.seq), 0) : undefined),
    [detail],
  );
  const detailStuckMin = useMemo(() => {
    if (!detail) return null;
    const linked = detail.job_id ? jobMap.get(detail.job_id) : undefined;
    if (linked) {
      return getStuckMinutes(
        linked.state,
        linked.updated_at || linked.created_at,
        nowMs,
        undefined,
        linked.worker_alive,
      );
    }
    return getStuckMinutes(detail.exec_state, detail.updated_at, nowMs);
  }, [detail, jobMap, nowMs]);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      setSelectedArtifactId(null);
      setArtifactPreview(null);
      return;
    }
    let alive = true;
    setLoadingDetail(true);
    api
      .threadDetail(selectedId)
      .then((res) => {
        if (!alive) return;
        setDetail(res);
        setSelectedArtifactId((prev) =>
          prev && res.artifacts.some((a) => a.artifact_id === prev) ? prev : (res.artifacts[0]?.artifact_id ?? null),
        );
      })
      .catch((err: Error) => {
        if (alive) onNotify(err.message, true);
      })
      .finally(() => {
        if (alive) setLoadingDetail(false);
      });
    return () => {
      alive = false;
    };
  }, [selectedId, threads, onNotify]);

  useEffect(() => {
    if (!selectedArtifactId || subTab !== "artifacts") {
      setArtifactPreview(null);
      return;
    }
    let alive = true;
    setLoadingArtifact(true);
    api
      .artifactPreview(selectedArtifactId)
      .then((res) => {
        if (alive) setArtifactPreview(res);
      })
      .catch((err: Error) => {
        if (alive) onNotify(err.message, true);
      })
      .finally(() => {
        if (alive) setLoadingArtifact(false);
      });
    return () => {
      alive = false;
    };
  }, [selectedArtifactId, subTab, onNotify]);

  const handleCopyWakeup = async () => {
    if (!detail?.wakeup_prompt) return;
    try {
      await navigator.clipboard.writeText(detail.wakeup_prompt);
      setCopied(true);
      onNotify(t("copied"));
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      onNotify(detail.wakeup_prompt);
    }
  };

  const handleToggleState = async () => {
    if (!detail) return;
    setBusyAction(true);
    try {
      const next = detail.state === "closed" ? "open" : "closed";
      await api.setThreadState(detail.thread_id, next);
      onNotify(t("actionSuccess"));
      onRefresh();
    } catch (err) {
      onNotify((err as Error).message, true);
    } finally {
      setBusyAction(false);
    }
  };

  const handleToggleArchive = async () => {
    if (!detail) return;
    setBusyAction(true);
    try {
      await api.archiveThread(detail.thread_id, !detail.archived);
      onNotify(t("actionSuccess"));
      onRefresh();
    } catch (err) {
      onNotify((err as Error).message, true);
    } finally {
      setBusyAction(false);
    }
  };

  const handleCloseAndArchive = async () => {
    if (!detail) return;
    setBusyAction(true);
    try {
      await api.closeAndArchiveThread(detail.thread_id);
      onNotify(t("actionSuccess"));
      onRefresh();
    } catch (err) {
      onNotify((err as Error).message, true);
    } finally {
      setBusyAction(false);
    }
  };

  useEffect(() => {
    if (!pruneOpen) {
      setPrunePreview(null);
      return;
    }
    let alive = true;
    setPruneLoading(true);
    api
      .pruneThreads({
        older_than_days: pruneDays,
        cwd: cwdFilter || undefined,
        dry_run: true,
        close: true,
      })
      .then((res) => {
        if (alive) setPrunePreview(res);
      })
      .catch((err) => {
        if (alive) {
          setPrunePreview(null);
          onNotify((err as Error).message, true);
        }
      })
      .finally(() => {
        if (alive) setPruneLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [pruneOpen, pruneDays, cwdFilter, threads, onNotify]);

  const handleConfirmPrune = async () => {
    if (!prunePreview || prunePreview.count === 0) return;
    setBusyAction(true);
    try {
      const res = await api.pruneThreads({
        older_than_days: pruneDays,
        cwd: cwdFilter || undefined,
        dry_run: false,
        close: true,
      });
      onNotify(t.pruneDone(res.count));
      setPruneOpen(false);
      onRefresh();
    } catch (err) {
      onNotify((err as Error).message, true);
    } finally {
      setBusyAction(false);
    }
  };

  const hasActiveFilters = Boolean(query.trim() || cwdFilter || stateFilter || includeArchived);
  const resetFilters = () => {
    onQueryChange("");
    onCwdChange("");
    onStateChange("");
    onIncludeArchivedChange(false);
  };

  const repoOptions = useMemo<SelectOption[]>(
    () => [
      { value: "", label: t("allRepos") },
      ...repos.map((r) => ({
        value: r.path,
        label: r.name || r.path,
      })),
    ],
    [repos, t],
  );

  const stateOptions = useMemo<SelectOption[]>(
    () => [
      { value: "", label: t("allStates") },
      ...THREAD_STATES.map((st) => ({
        value: st,
        label: t.state(st),
        tone: stateTone(st),
      })),
    ],
    [t],
  );

  const isDiffArtifact = (art: ArtifactPreview) =>
    art.kind === "patch" ||
    art.name.endsWith(".patch") ||
    art.name.endsWith(".diff") ||
    art.content.startsWith("diff --git ");

  const ticketCount =
    (detail?.decisions.length ?? 0) + (detail?.approvals.length ?? 0) + (detail?.reviews.length ?? 0);

  const subTabOptions = useMemo(
    () => [
      {
        value: "messages" as const,
        label: (
          <>
            <span>{t("tabMessages")}</span>
            <span className="font-mono-code text-[10px] opacity-70 tabular-nums">
              {detail?.messages.length ?? 0}
            </span>
          </>
        ),
      },
      {
        value: "artifacts" as const,
        label: (
          <>
            <span>{t("tabArtifacts")}</span>
            <span className="font-mono-code text-[10px] opacity-70 tabular-nums">
              {detail?.artifacts.length ?? 0}
            </span>
          </>
        ),
      },
      {
        value: "tickets" as const,
        label: (
          <>
            <span>{t("tabTickets")}</span>
            <span className="font-mono-code text-[10px] opacity-70 tabular-nums">{ticketCount}</span>
          </>
        ),
      },
    ],
    [detail?.artifacts.length, detail?.messages.length, t, ticketCount],
  );

  return (
    <div className="grid h-full min-h-0 grid-cols-1 gap-4 lg:grid-cols-[364px_minmax(0,1fr)]">
      {/* Left column: Filter bar + Thread list */}
      <section className="acrylic-pane flex min-h-0 flex-col rounded-2xl p-3.5">
        <div className="shrink-0 space-y-2.5 border-b border-[var(--border-subtle)] pb-3.5">
          <div className="relative">
            <Search className="pointer-events-none absolute left-3 top-2.5 h-3.5 w-3.5 text-[var(--ink-muted)]" />
            <input
              type="text"
              value={query}
              onChange={(e) => onQueryChange(e.target.value)}
              placeholder={t("searchThreadsPlaceholder")}
              className="input-acrylic w-full rounded-xl py-1.5 pl-8 pr-7 text-xs"
            />
            {query && (
              <button
                type="button"
                onClick={() => onQueryChange("")}
                aria-label={t("clearSearch")}
                className="absolute right-1.5 top-1.5 inline-flex h-5 w-5 items-center justify-center rounded-md text-[var(--ink-muted)] hover:bg-[var(--acrylic-hover)] hover:text-[var(--ink-primary)]"
              >
                <X className="h-3 w-3" />
              </button>
            )}
          </div>
          <div className="grid grid-cols-2 gap-1.5">
            <AcrylicSelect
              options={repoOptions}
              value={cwdFilter}
              onChange={onCwdChange}
              ariaLabel={t("allRepos")}
            />
            <AcrylicSelect
              options={stateOptions}
              value={stateFilter}
              onChange={onStateChange}
              ariaLabel={t("allStates")}
              align="right"
            />
          </div>
          <div className="flex items-center justify-between gap-2 pt-0.5">
            <div className="min-w-0 flex-1">
              <ToggleSwitch
                checked={includeArchived}
                onChange={onIncludeArchivedChange}
                label={t("showArchived")}
              />
            </div>
            <div className="flex shrink-0 items-center gap-1">
              <button
                type="button"
                onClick={() => setPruneOpen((v) => !v)}
                aria-expanded={pruneOpen}
                className="btn-acrylic inline-flex shrink-0 items-center gap-1 rounded-lg px-2 py-0.5 text-[11px] font-medium text-[var(--ink-secondary)]"
              >
                <ArchiveX className="h-2.5 w-2.5" />
                {t("archiveStale")}
              </button>
              {hasActiveFilters && (
                <button
                  type="button"
                  onClick={resetFilters}
                  className="btn-acrylic inline-flex shrink-0 items-center gap-1 rounded-lg px-2 py-0.5 text-[11px] font-medium text-[var(--ink-secondary)]"
                >
                  <RotateCcw className="h-2.5 w-2.5" />
                  {t("resetFilters")}
                </button>
              )}
            </div>
          </div>
          {pruneOpen && (
            <div className="acrylic-inset mt-1.5 space-y-2 rounded-xl p-2.5 text-[11px]">
              <div className="flex flex-wrap items-center gap-1">
                {PRUNE_DAY_PRESETS.map((days) => (
                  <button
                    key={days}
                    type="button"
                    disabled={busyAction}
                    onClick={() => setPruneDays(days)}
                    className={`rounded-lg px-2 py-0.5 font-medium transition-colors ${
                      pruneDays === days
                        ? "btn-primary"
                        : "btn-acrylic text-[var(--ink-secondary)]"
                    }`}
                  >
                    {days}d
                  </button>
                ))}
              </div>
              <div className="text-[var(--ink-muted)]">{t("archiveStaleHint")}</div>
              {pruneLoading ? (
                <div className="text-[var(--ink-secondary)]">{t("archiveStaleChecking")}</div>
              ) : prunePreview && prunePreview.count > 0 ? (
                <div className="space-y-1">
                  <div className="font-medium text-[var(--ink-primary)]">
                    {t.pruneMatched(prunePreview.count)}
                  </div>
                  <ul className="space-y-0.5 text-[var(--ink-secondary)]">
                    {prunePreview.threads.slice(0, 5).map((item) => (
                      <li key={item.thread_id} className="truncate">
                        • {item.title || t("untitledThread")}
                      </li>
                    ))}
                    {prunePreview.count > 5 && (
                      <li className="text-[var(--ink-muted)]">
                        {t.pruneMore(prunePreview.count - 5)}
                      </li>
                    )}
                  </ul>
                </div>
              ) : (
                <div className="text-[var(--ink-secondary)]">{t("archiveStaleEmpty")}</div>
              )}
              <div className="flex items-center justify-end gap-1.5">
                <button
                  type="button"
                  disabled={busyAction}
                  onClick={() => setPruneOpen(false)}
                  className="btn-acrylic rounded-lg px-2.5 py-1 font-medium text-[var(--ink-secondary)]"
                >
                  {t("archiveStaleCancel")}
                </button>
                <button
                  type="button"
                  disabled={busyAction || pruneLoading || !prunePreview || prunePreview.count === 0}
                  onClick={handleConfirmPrune}
                  className="btn-primary inline-flex items-center gap-1 rounded-lg px-2.5 py-1 font-medium disabled:opacity-50"
                >
                  <ArchiveX className="h-3 w-3" />
                  {t("closeAndArchive")}
                  {prunePreview ? ` (${prunePreview.count})` : ""}
                </button>
              </div>
            </div>
          )}
        </div>

        <div className="scroller mt-3 min-h-0 flex-1 space-y-2 overflow-y-auto pr-1">
          {threads.length === 0 ? (
            <div className="flex flex-col items-center justify-center px-4 py-12 text-center">
              <MessageSquare className="mb-2 h-6 w-6 text-[var(--ink-muted)] opacity-60" />
              <div className="text-xs font-medium text-[var(--ink-secondary)]">{t("noThreads")}</div>
              <div className="mt-1 text-[11px] text-[var(--ink-muted)]">{t("noThreadsHint")}</div>
              {hasActiveFilters && (
                <button
                  type="button"
                  onClick={resetFilters}
                  className="btn-acrylic mt-3 inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium"
                >
                  <RotateCcw className="h-3 w-3" />
                  {t("resetFilters")}
                </button>
              )}
            </div>
          ) : (
            threads.map((th) => {
              const active = th.thread_id === selectedId;
              const pending = (th.pending_decisions || 0) + (th.pending_approvals || 0);
              const titleText = th.title?.trim() || t("untitledThread");
              return (
                <button
                  key={th.thread_id}
                  type="button"
                  data-active={active}
                  onClick={() => onSelect(th.thread_id)}
                  className="row-interactive w-full rounded-xl p-3 text-left"
                >
                  <div className="flex items-start justify-between gap-2.5">
                    <span
                      className="min-w-0 line-clamp-2 text-[13.5px] font-medium leading-snug text-[var(--ink-primary)]"
                      title={titleText}
                    >
                      {titleText}
                    </span>
                    <Badge tone={stateTone(th.state)} title={th.state}>
                      {t.state(th.state)}
                    </Badge>
                  </div>
                  <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--ink-muted)]">
                    {th.repo_name && (
                      <span
                        title={th.cwd || th.repo_name}
                        className="inline-flex max-w-full items-center gap-1 rounded-md bg-[var(--acrylic-inset)] px-1.5 py-0.5 text-[10px] text-[var(--ink-secondary)]"
                      >
                        <FolderGit2 className="h-2.5 w-2.5 shrink-0" />
                        <span className="truncate">{th.repo_name}</span>
                      </span>
                    )}
                    {th.archived && <Badge tone="neutral">{t("archivedTag")}</Badge>}
                    {pending > 0 && <Badge tone="warn">{pending}!</Badge>}
                  </div>
                  <div className="mt-2 flex items-center justify-between text-[11px] text-[var(--ink-muted)] tabular-nums">
                    <div className="flex items-center gap-2.5">
                      <span className="inline-flex items-center gap-1">
                        <MessageSquare className="h-3 w-3" />
                        {t.num(th.messages_count ?? 0, 0)}
                      </span>
                      <span className="inline-flex items-center gap-1">
                        <Package className="h-3 w-3" />
                        {t.num(th.artifacts_count ?? 0, 0)}
                      </span>
                    </div>
                    <span>{shortTime(th.updated_at)}</span>
                  </div>
                </button>
              );
            })
          )}
        </div>
      </section>

      {/* Right column: Thread Detail */}
      <section className="acrylic-pane flex min-h-0 flex-col overflow-hidden rounded-2xl p-5">
        {!detail ? (
          loadingDetail ? (
            <div className="space-y-3 p-2">
              <div className="rp-skeleton h-6 w-2/5" />
              <div className="rp-skeleton h-4 w-3/4" />
              <div className="rp-skeleton h-28 w-full" />
              <div className="rp-skeleton h-28 w-full" />
            </div>
          ) : (
            <div className="flex flex-1 flex-col items-center justify-center text-center text-sm text-[var(--ink-muted)]">
              <MessageSquare className="mb-2.5 h-8 w-8 opacity-40" />
              <p>{t("selectThread")}</p>
            </div>
          )
        ) : (
          <div key={detail.thread_id} className="panel-enter scroller flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto pr-1">
            {/* Header */}
            <div className="flex shrink-0 flex-wrap items-start justify-between gap-3 border-b border-[var(--border-subtle)] pb-4">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="wrap-anywhere text-[17px] font-semibold tracking-tight text-[var(--ink-primary)]">
                    {detail.title?.trim() || t("untitledThread")}
                  </h2>
                  <Badge tone={stateTone(detail.state)} title={detail.state}>
                    {t.state(detail.state)}
                  </Badge>
                  {detail.archived && <Badge tone="neutral">{t("archivedTag")}</Badge>}
                  {detail.exec_state && (
                    <Badge tone={stateTone(detail.exec_state)} title={detail.exec_state}>
                      {t("execPrefix")}: {t.state(detail.exec_state)}
                    </Badge>
                  )}
                  {detailStuckMin !== null && <Badge tone="err">{t.stuck(detailStuckMin)}</Badge>}
                </div>
                {detail.goal && (
                  <p className="wrap-anywhere mt-1.5 text-[13.5px] leading-relaxed text-[var(--ink-secondary)]">
                    {detail.goal}
                  </p>
                )}
                <div className="mt-2 flex flex-wrap items-center gap-2 font-mono-code text-xs text-[var(--ink-muted)]">
                  <span className="wrap-anywhere">{detail.thread_id}</span>
                  {detail.cwd && <span className="wrap-anywhere">· {detail.cwd}</span>}
                  {detail.job_id && (
                    <button
                      type="button"
                      onClick={() => onJumpJob(detail.job_id!)}
                      className="pill-accent inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] hover:opacity-85"
                    >
                      <ExternalLink className="h-2.5 w-2.5 shrink-0" />
                      {t("linkedJob")}: {detail.job_id}
                    </button>
                  )}
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  disabled={!detail.wakeup_prompt}
                  onClick={handleCopyWakeup}
                  className="btn-primary inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium"
                >
                  <span className="copy-morph-wrap" aria-hidden="true">
                    <Copy className="copy-morph-icon h-3.5 w-3.5" data-shown={!copied} />
                    <Check className="copy-morph-icon h-3.5 w-3.5" data-shown={copied} />
                  </span>
                  {copied ? t("copied") : t("copyWakeup")}
                </button>
                {!detail.archived && detail.state !== "closed" && (
                  <button
                    type="button"
                    disabled={busyAction}
                    onClick={handleCloseAndArchive}
                    className="btn-acrylic inline-flex items-center gap-1.5 rounded-xl px-2.5 py-1.5 text-xs font-medium"
                  >
                    <ArchiveX className="h-3.5 w-3.5" />
                    {t("closeAndArchive")}
                  </button>
                )}
                <button
                  type="button"
                  disabled={busyAction}
                  onClick={handleToggleState}
                  className="btn-acrylic inline-flex items-center gap-1.5 rounded-xl px-2.5 py-1.5 text-xs font-medium"
                >
                  {detail.state === "closed" ? <Unlock className="h-3.5 w-3.5" /> : <Lock className="h-3.5 w-3.5" />}
                  {detail.state === "closed" ? t("reopenThread") : t("closeThread")}
                </button>
                <button
                  type="button"
                  disabled={busyAction}
                  onClick={handleToggleArchive}
                  className="btn-acrylic inline-flex items-center gap-1.5 rounded-xl px-2.5 py-1.5 text-xs font-medium"
                >
                  {detail.archived ? (
                    <ArchiveRestore className="h-3.5 w-3.5" />
                  ) : (
                    <Archive className="h-3.5 w-3.5" />
                  )}
                  {detail.archived ? t("restoreThread") : t("archiveThread")}
                </button>
              </div>
            </div>

            {/* Must preserve strip */}
            {detail.must_preserve.length > 0 && (
              <div className="acrylic-inset scroller max-h-44 shrink-0 overflow-y-auto rounded-xl px-3 py-2">
                <div className="mb-1 text-xs font-semibold text-[var(--ink-secondary)]">
                  {t("mustPreserve")}
                </div>
                <ul className="space-y-1 text-[13px] text-[var(--ink-secondary)]">
                  {detail.must_preserve.map((item, idx) => (
                    <li key={idx} className="flex items-start gap-1.5">
                      <span className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--accent)]" />
                      <span className="wrap-anywhere">{item}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {/* Sliding iOS Sub-tabs */}
            <div className="flex shrink-0 items-center justify-between border-b border-[var(--border-subtle)] pb-2.5">
              <SegmentedControl options={subTabOptions} value={subTab} onChange={setSubTab} size="sm" />
            </div>

            {/* Tab content */}
            <div key={subTab} className="panel-enter min-h-0 flex-1">
              {subTab === "messages" && (
                <div className="space-y-3">
                  {detail.messages.length === 0 ? (
                    <p className="py-8 text-center text-xs text-[var(--ink-muted)]">{t("noMessages")}</p>
                  ) : (
                    detail.messages.map((msg) => (
                      <article key={msg.message_id} className="acrylic-inset rounded-2xl p-4">
                        <div className="flex flex-wrap items-center justify-between gap-2 pb-2">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="text-[13.5px] font-semibold text-[var(--ink-primary)]">{msg.sender}</span>
                            <Badge
                              tone={msg.role === "reviewer" ? "warn" : msg.role === "architect" ? "accent" : "neutral"}
                              title={msg.role}
                            >
                              {t.tag(msg.role)}
                            </Badge>
                            <Badge tone="neutral" title={msg.kind}>
                              {t.tag(msg.kind)}
                            </Badge>
                            <span className="font-mono-code text-[10px] text-[var(--ink-muted)]">#{msg.seq}</span>
                          </div>
                          <span className="text-[11px] text-[var(--ink-muted)] tabular-nums">
                            {shortTime(msg.created_at)}
                          </span>
                        </div>
                        <pre className="wrap-anywhere whitespace-pre-wrap font-sans text-[14px] leading-[1.7] text-[var(--ink-primary)]">
                          {msg.body}
                        </pre>
                        {msg.artifact_refs.length > 0 && (
                          <div className="mt-2 flex flex-wrap gap-1.5">
                            {msg.artifact_refs.map((ref) => {
                              const linked = detail.artifacts.some((a) => a.artifact_id === ref);
                              return linked ? (
                                <button
                                  key={ref}
                                  type="button"
                                  title={t("openArtifactHint")}
                                  onClick={() => {
                                    setSelectedArtifactId(ref);
                                    setSubTab("artifacts");
                                  }}
                                  className="pill-accent inline-flex items-center gap-1 rounded-md px-2 py-0.5 font-mono-code text-[10px] hover:opacity-85"
                                >
                                  <FileCode2 className="h-2.5 w-2.5 shrink-0" />
                                  {ref}
                                </button>
                              ) : (
                                <span
                                  key={ref}
                                  className="pill-neutral rounded-md px-2 py-0.5 font-mono-code text-[10px]"
                                >
                                  {ref}
                                </span>
                              );
                            })}
                          </div>
                        )}
                      </article>
                    ))
                  )}
                </div>
              )}

              {subTab === "artifacts" && (
                <div className="grid grid-cols-1 gap-3 xl:grid-cols-[220px_minmax(0,1fr)]">
                  <div className="space-y-1.5">
                    {detail.artifacts.length === 0 ? (
                      <p className="py-8 text-center text-xs text-[var(--ink-muted)]">{t("noArtifacts")}</p>
                    ) : (
                      detail.artifacts.map((art) => (
                        <button
                          key={art.artifact_id}
                          type="button"
                          data-active={art.artifact_id === selectedArtifactId}
                          onClick={() => setSelectedArtifactId(art.artifact_id)}
                          className="row-interactive w-full rounded-xl p-2.5 text-left"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span
                              title={art.name}
                              className="inline-flex min-w-0 items-center gap-1.5 truncate font-mono-code text-xs font-medium text-[var(--ink-primary)]"
                            >
                              <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
                              <span className="truncate">{art.name}</span>
                            </span>
                            <Badge tone="accent" title={art.kind}>
                              {t.tag(art.kind)}
                            </Badge>
                          </div>
                          {art.summary && (
                            <p className="mt-1 line-clamp-2 text-[11px] text-[var(--ink-secondary)]">{art.summary}</p>
                          )}
                          <div className="mt-1.5 flex items-center justify-between font-mono-code text-[10px] text-[var(--ink-muted)]">
                            <span>{formatBytes(art.size_bytes)}</span>
                            <span>{art.sha256.slice(0, 10)}</span>
                          </div>
                        </button>
                      ))
                    )}
                  </div>

                  <div className="min-w-0">
                    {loadingArtifact ? (
                      <div className="space-y-2.5 p-1">
                        <div className="rp-skeleton h-5 w-1/3" />
                        <div className="rp-skeleton h-56 w-full" />
                      </div>
                    ) : artifactPreview ? (
                      <div className="space-y-2.5">
                        <div className="flex flex-wrap items-center gap-2">
                          <Badge tone="ok">
                            <CheckCircle2 className="h-3 w-3" />
                            {t("shaVerified")}
                          </Badge>
                          {artifactPreview.redacted && (
                            <Badge tone="warn">
                              <ShieldAlert className="h-3 w-3" />
                              {t("redactedBadge")}
                            </Badge>
                          )}
                          {artifactPreview.truncated && <Badge tone="neutral">{t("truncatedPreview")}</Badge>}
                          <span className="font-mono-code text-[11px] text-[var(--ink-muted)]">
                            {artifactPreview.sha256.slice(0, 16)}… · {formatBytes(artifactPreview.size_bytes)}
                          </span>
                        </div>
                        {!artifactPreview.preview_available ? (
                          <div className="acrylic-inset rounded-xl p-4 text-xs text-[var(--ink-secondary)]">
                            {t("binaryMetaOnly")}
                          </div>
                        ) : isDiffArtifact(artifactPreview) ? (
                          <DiffViewer rawText={artifactPreview.content} title={artifactPreview.name} t={t} />
                        ) : (
                          <pre className="acrylic-inset scroller wrap-anywhere max-h-[520px] overflow-auto rounded-xl p-3.5 font-mono-code text-[13px] leading-[1.6] text-[var(--ink-primary)] whitespace-pre-wrap">
                            {artifactPreview.content}
                          </pre>
                        )}
                      </div>
                    ) : null}
                  </div>
                </div>
              )}

              {subTab === "tickets" && (
                <div className="space-y-3">
                  {ticketCount === 0 ? (
                    <p className="py-8 text-center text-xs text-[var(--ink-muted)]">{t("noTickets")}</p>
                  ) : (
                    <>
                      {detail.decisions.map((dec) => (
                        <div key={dec.decision_id} className="acrylic-inset space-y-1.5 rounded-xl p-3">
                          <div className="flex items-center justify-between gap-2">
                            <span className="wrap-anywhere text-[13.5px] font-semibold text-[var(--ink-primary)]">
                              {dec.question}
                            </span>
                            <div className="flex shrink-0 items-center gap-1.5">
                              <EvidenceBadge
                                check={checkDecisionEvidence(dec, { knownJobIds, knownArtifactIds, maxSeq })}
                                t={t}
                              />
                              <Badge tone={stateTone(dec.status)} title={dec.status}>
                                {t.state(dec.status)}
                              </Badge>
                            </div>
                          </div>
                          {dec.decision && (
                            <div className="wrap-anywhere text-[13px] text-[var(--ink-secondary)]">
                              <strong className="text-[var(--ink-primary)]">{t("decisionResult")}:</strong>{" "}
                              {dec.decision}
                            </div>
                          )}
                          {dec.rationale && (
                            <div className="wrap-anywhere text-xs text-[var(--ink-muted)]">{dec.rationale}</div>
                          )}
                        </div>
                      ))}
                      {detail.approvals.map((apr) => (
                        <div key={apr.approval_id} className="acrylic-inset space-y-1 rounded-xl p-3">
                          <div className="flex items-center justify-between gap-2">
                            <span className="wrap-anywhere text-[13.5px] font-semibold text-[var(--ink-primary)]">
                              [{t.tag(apr.action)}] {apr.summary}
                            </span>
                            <Badge tone={stateTone(apr.status)} title={apr.status}>
                              {t.state(apr.status)}
                            </Badge>
                          </div>
                          {apr.decision_note && (
                            <div className="wrap-anywhere text-[11px] text-[var(--ink-secondary)]">
                              {apr.decision_note}
                            </div>
                          )}
                        </div>
                      ))}
                      {detail.reviews.map((rev) => (
                        <div key={rev.review_id} className="acrylic-inset space-y-1.5 rounded-xl p-3">
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-[13.5px] font-semibold text-[var(--ink-primary)]">
                              {t("externalReviewVerdict")} · {rev.reviewer}
                            </span>
                            <Badge tone={stateTone(rev.verdict)} title={rev.verdict}>
                              {t.state(rev.verdict)}
                            </Badge>
                          </div>
                          {rev.summary && (
                            <p className="wrap-anywhere text-[13px] leading-relaxed text-[var(--ink-secondary)]">{rev.summary}</p>
                          )}
                          {rev.blocking_findings.length > 0 && (() => {
                            const revPaths = jobMap.get(rev.job_id)?.touched_files;
                            const revCtx = { knownJobIds, knownArtifactIds, maxSeq, knownPaths: revPaths };
                            return (
                              <ul className="space-y-1 text-[13px] text-[var(--err-ink)]">
                                {rev.blocking_findings.map((f, idx) => (
                                  <li key={idx} className="wrap-anywhere flex flex-wrap items-start gap-1.5">
                                    <span className="min-w-0 flex-1">• {f}</span>
                                    <EvidenceBadge
                                      check={checkFindingEvidence(f, revCtx)}
                                      t={t}
                                      className="mt-0.5 px-1.5 py-0 text-[10px]"
                                    />
                                  </li>
                                ))}
                              </ul>
                            );
                          })()}
                        </div>
                      ))}
                    </>
                  )}
                </div>
              )}
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
