import { useEffect, useState } from "react";
import {
  Archive,
  ArchiveRestore,
  Check,
  CheckCircle2,
  Copy,
  ExternalLink,
  FileCode2,
  FolderGit2,
  Lock,
  MessageSquare,
  Package,
  Search,
  ShieldAlert,
  Unlock,
} from "lucide-react";
import { api } from "../api";
import { Badge, stateTone } from "../components/Badge";
import { DiffViewer } from "../components/DiffViewer";
import { formatBytes, shortTime, type I18nKey } from "../i18n";
import type { ArtifactPreview, RepoFilterItem, ThreadDetail, ThreadSummary } from "../types";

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
  t: (k: I18nKey) => string;
}) {
  const [detail, setDetail] = useState<ThreadDetail | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [subTab, setSubTab] = useState<"messages" | "artifacts" | "tickets">("messages");
  const [selectedArtifactId, setSelectedArtifactId] = useState<string | null>(null);
  const [artifactPreview, setArtifactPreview] = useState<ArtifactPreview | null>(null);
  const [loadingArtifact, setLoadingArtifact] = useState(false);
  const [copied, setCopied] = useState(false);
  const [busyAction, setBusyAction] = useState(false);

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
      setTimeout(() => setCopied(false), 1800);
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

  const isDiffArtifact = (art: ArtifactPreview) =>
    art.kind === "patch" ||
    art.name.endsWith(".patch") ||
    art.name.endsWith(".diff") ||
    art.content.startsWith("diff --git ");

  const ticketCount =
    (detail?.decisions.length ?? 0) + (detail?.approvals.length ?? 0) + (detail?.reviews.length ?? 0);

  return (
    <div className="grid h-full min-h-0 grid-cols-1 gap-4 lg:grid-cols-[350px_minmax(0,1fr)]">
      {/* Left column: Filter bar + Thread list */}
      <section className="acrylic-pane flex min-h-0 flex-col rounded-2xl p-3">
        <div className="space-y-2 pb-3 border-b border-[var(--border-subtle)]">
          <div className="relative">
            <Search className="pointer-events-none absolute left-3 top-2.5 h-3.5 w-3.5 text-[var(--ink-muted)]" />
            <input
              type="text"
              value={query}
              onChange={(e) => onQueryChange(e.target.value)}
              placeholder={t("searchThreadsPlaceholder")}
              className="input-acrylic w-full rounded-xl py-1.5 pl-8 pr-3 text-xs"
            />
          </div>
          <div className="grid grid-cols-2 gap-1.5">
            <select
              value={cwdFilter}
              onChange={(e) => onCwdChange(e.target.value)}
              aria-label={t("allRepos")}
              className="input-acrylic rounded-lg px-2 py-1 text-xs"
            >
              <option value="">{t("allRepos")}</option>
              {repos.map((r) => (
                <option key={r.path} value={r.path}>
                  {r.name || r.path}
                </option>
              ))}
            </select>
            <select
              value={stateFilter}
              onChange={(e) => onStateChange(e.target.value)}
              aria-label={t("allStates")}
              className="input-acrylic rounded-lg px-2 py-1 text-xs"
            >
              <option value="">{t("allStates")}</option>
              {THREAD_STATES.map((st) => (
                <option key={st} value={st}>
                  {st}
                </option>
              ))}
            </select>
          </div>
          <label className="flex cursor-pointer items-center justify-between px-0.5 text-[11px] text-[var(--ink-secondary)]">
            <span>{t("showArchived")}</span>
            <input
              type="checkbox"
              checked={includeArchived}
              onChange={(e) => onIncludeArchivedChange(e.target.checked)}
              className="h-3.5 w-3.5 rounded"
            />
          </label>
        </div>

        <div className="scroller mt-2 flex-1 space-y-1.5 overflow-y-auto pr-1">
          {threads.length === 0 ? (
            <div className="flex flex-col items-center justify-center px-4 py-12 text-center">
              <MessageSquare className="mb-2 h-6 w-6 text-[var(--ink-muted)] opacity-60" />
              <div className="text-xs font-medium text-[var(--ink-secondary)]">{t("noThreads")}</div>
              <div className="mt-1 text-[11px] text-[var(--ink-muted)]">{t("noThreadsHint")}</div>
            </div>
          ) : (
            threads.map((th) => {
              const active = th.thread_id === selectedId;
              const pending = (th.pending_decisions || 0) + (th.pending_approvals || 0);
              return (
                <button
                  key={th.thread_id}
                  type="button"
                  data-active={active}
                  onClick={() => onSelect(th.thread_id)}
                  className="row-interactive w-full rounded-xl p-2.5 text-left"
                >
                  <div className="flex items-start justify-between gap-2">
                    <span className="line-clamp-2 text-[13px] font-medium leading-snug text-[var(--ink-primary)]">
                      {th.title}
                    </span>
                    <Badge tone={stateTone(th.state)} className="shrink-0">
                      {th.state}
                    </Badge>
                  </div>
                  <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--ink-muted)]">
                    {th.repo_name && (
                      <span className="inline-flex items-center gap-1 rounded-md bg-[var(--acrylic-inset)] px-1.5 py-0.5 text-[10px] text-[var(--ink-secondary)]">
                        <FolderGit2 className="h-2.5 w-2.5" />
                        {th.repo_name}
                      </span>
                    )}
                    {th.archived && <Badge tone="neutral">{t("archivedTag")}</Badge>}
                    {pending > 0 && <Badge tone="warn">{pending}!</Badge>}
                  </div>
                  <div className="mt-2 flex items-center justify-between text-[11px] text-[var(--ink-muted)] tabular-nums">
                    <div className="flex items-center gap-2.5">
                      <span className="inline-flex items-center gap-1">
                        <MessageSquare className="h-3 w-3" />
                        {th.messages_count ?? 0}
                      </span>
                      <span className="inline-flex items-center gap-1">
                        <Package className="h-3 w-3" />
                        {th.artifacts_count ?? 0}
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
      <section className="acrylic-pane flex min-h-0 flex-col rounded-2xl p-4">
        {!detail ? (
          <div className="flex flex-1 flex-col items-center justify-center text-center text-sm text-[var(--ink-muted)]">
            <MessageSquare className="mb-2.5 h-8 w-8 opacity-40" />
            <p>{loadingDetail ? "..." : t("selectThread")}</p>
          </div>
        ) : (
          <div key={detail.thread_id} className="panel-enter flex min-h-0 flex-1 flex-col gap-3">
            {/* Header */}
            <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--border-subtle)] pb-3">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2">
                  <h2 className="text-base font-semibold tracking-tight text-[var(--ink-primary)]">
                    {detail.title}
                  </h2>
                  <Badge tone={stateTone(detail.state)}>{detail.state}</Badge>
                  {detail.archived && <Badge tone="neutral">{t("archivedTag")}</Badge>}
                  {detail.exec_state && <Badge tone={stateTone(detail.exec_state)}>exec: {detail.exec_state}</Badge>}
                </div>
                {detail.goal && (
                  <p className="mt-1 text-xs leading-relaxed text-[var(--ink-secondary)]">{detail.goal}</p>
                )}
                <div className="mt-2 flex flex-wrap items-center gap-2 font-mono-code text-[11px] text-[var(--ink-muted)]">
                  <span>{detail.thread_id}</span>
                  {detail.cwd && <span>· {detail.cwd}</span>}
                  {detail.job_id && (
                    <button
                      type="button"
                      onClick={() => onJumpJob(detail.job_id!)}
                      className="pill-accent inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] hover:opacity-85"
                    >
                      <ExternalLink className="h-2.5 w-2.5" />
                      {t("linkedJob")}: {detail.job_id}
                    </button>
                  )}
                </div>
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  onClick={handleCopyWakeup}
                  className="btn-primary inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium"
                >
                  {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                  {copied ? t("copied") : t("copyWakeup")}
                </button>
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
              <div className="acrylic-inset rounded-xl px-3 py-2">
                <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-[var(--ink-muted)]">
                  {t("mustPreserve")}
                </div>
                <ul className="space-y-1 text-xs text-[var(--ink-secondary)]">
                  {detail.must_preserve.map((item, idx) => (
                    <li key={idx} className="flex items-start gap-1.5">
                      <span className="mt-1.5 h-1 w-1 shrink-0 rounded-full bg-[var(--accent)]" />
                      <span>{item}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {/* Sub-tabs */}
            <div className="flex items-center gap-1.5 border-b border-[var(--border-subtle)] pb-2">
              {(
                [
                  ["messages", `${t("tabMessages")} (${detail.messages.length})`],
                  ["artifacts", `${t("tabArtifacts")} (${detail.artifacts.length})`],
                  ["tickets", `${t("tabTickets")} (${ticketCount})`],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  onClick={() => setSubTab(key)}
                  className={`seg-btn rounded-xl px-3 py-1.5 text-xs font-medium ${
                    subTab === key
                      ? "pill-accent"
                      : "text-[var(--ink-secondary)] hover:bg-[var(--acrylic-hover)] hover:text-[var(--ink-primary)]"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>

            {/* Tab content */}
            <div key={subTab} className="panel-enter scroller min-h-0 flex-1 overflow-y-auto pr-1">
              {subTab === "messages" && (
                <div className="space-y-2.5">
                  {detail.messages.length === 0 ? (
                    <p className="py-8 text-center text-xs text-[var(--ink-muted)]">{t("noMessages")}</p>
                  ) : (
                    detail.messages.map((msg) => (
                      <article key={msg.message_id} className="acrylic-inset rounded-xl p-3">
                        <div className="flex flex-wrap items-center justify-between gap-2 pb-1.5">
                          <div className="flex items-center gap-2">
                            <span className="text-xs font-semibold text-[var(--ink-primary)]">{msg.sender}</span>
                            <Badge tone={msg.role === "reviewer" ? "warn" : msg.role === "architect" ? "accent" : "neutral"}>
                              {msg.role}
                            </Badge>
                            <Badge tone="neutral">{msg.kind}</Badge>
                            <span className="font-mono-code text-[10px] text-[var(--ink-muted)]">#{msg.seq}</span>
                          </div>
                          <span className="text-[11px] text-[var(--ink-muted)] tabular-nums">
                            {shortTime(msg.created_at)}
                          </span>
                        </div>
                        <pre className="whitespace-pre-wrap break-words font-sans text-xs leading-relaxed text-[var(--ink-primary)]">
                          {msg.body}
                        </pre>
                        {msg.artifact_refs.length > 0 && (
                          <div className="mt-2 flex flex-wrap gap-1.5">
                            {msg.artifact_refs.map((ref) => (
                              <span key={ref} className="pill-neutral rounded-md px-2 py-0.5 font-mono-code text-[10px]">
                                {ref}
                              </span>
                            ))}
                          </div>
                        )}
                      </article>
                    ))
                  )}
                </div>
              )}

              {subTab === "artifacts" && (
                <div className="grid grid-cols-1 gap-3 xl:grid-cols-[216px_minmax(0,1fr)]">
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
                            <span className="inline-flex min-w-0 items-center gap-1.5 truncate font-mono-code text-xs font-medium text-[var(--ink-primary)]">
                              <FileCode2 className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
                              <span className="truncate">{art.name}</span>
                            </span>
                            <Badge tone="accent">{art.kind}</Badge>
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
                      <div className="acrylic-inset rounded-xl p-8 text-center text-xs text-[var(--ink-muted)]">...</div>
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
                          <pre className="acrylic-inset scroller max-h-[520px] overflow-auto rounded-xl p-3 font-mono-code text-[12px] leading-5 text-[var(--ink-primary)] whitespace-pre-wrap break-words">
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
                        <div key={dec.decision_id} className="acrylic-inset rounded-xl p-3 space-y-1.5">
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-xs font-semibold text-[var(--ink-primary)]">{dec.question}</span>
                            <Badge tone={stateTone(dec.status)}>{dec.status}</Badge>
                          </div>
                          {dec.decision && (
                            <div className="text-xs text-[var(--ink-secondary)]">
                              <strong className="text-[var(--ink-primary)]">{t("decisionResult")}:</strong> {dec.decision}
                            </div>
                          )}
                          {dec.rationale && <div className="text-[11px] text-[var(--ink-muted)]">{dec.rationale}</div>}
                        </div>
                      ))}
                      {detail.approvals.map((apr) => (
                        <div key={apr.approval_id} className="acrylic-inset rounded-xl p-3 space-y-1">
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-xs font-semibold text-[var(--ink-primary)]">
                              [{apr.action}] {apr.summary}
                            </span>
                            <Badge tone={stateTone(apr.status)}>{apr.status}</Badge>
                          </div>
                          {apr.decision_note && (
                            <div className="text-[11px] text-[var(--ink-secondary)]">{apr.decision_note}</div>
                          )}
                        </div>
                      ))}
                      {detail.reviews.map((rev) => (
                        <div key={rev.review_id} className="acrylic-inset rounded-xl p-3 space-y-1.5">
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-xs font-semibold text-[var(--ink-primary)]">
                              {t("externalReviewVerdict")} · {rev.reviewer}
                            </span>
                            <Badge tone={stateTone(rev.verdict)}>{rev.verdict}</Badge>
                          </div>
                          {rev.summary && <p className="text-xs text-[var(--ink-secondary)]">{rev.summary}</p>}
                          {rev.blocking_findings.length > 0 && (
                            <ul className="space-y-1 text-xs text-[var(--err-ink)]">
                              {rev.blocking_findings.map((f, idx) => (
                                <li key={idx}>• {f}</li>
                              ))}
                            </ul>
                          )}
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
