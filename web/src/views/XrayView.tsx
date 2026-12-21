import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Copy,
  FileDiff,
  GitMerge,
  MessageSquarePlus,
  RotateCcw,
  Send,
  ShieldAlert,
  ShieldCheck,
} from "lucide-react";
import { api } from "../api";
import { getStuckMinutes } from "../attention";
import { Badge, stateTone } from "../components/Badge";
import { DiffViewer } from "../components/DiffViewer";
import { EvidenceBadge } from "../components/EvidenceBadge";
import { ModalDialog } from "../components/ModalDialog";
import { checkFindingEvidence } from "../evidence";
import { shortTime, type Translator } from "../i18n";
import type { AnnotationSeverity, AnnotationSide, JobXrayResponse, SnapshotJob, SubmitReworkResult } from "../types";

export function XrayView({
  jobs,
  nowMs,
  selectedJobId,
  onSelectJob,
  onRefresh,
  onNotify,
  t,
}: {
  jobs: SnapshotJob[];
  nowMs?: number;
  selectedJobId: string | null;
  onSelectJob: (id: string) => void;
  onRefresh: () => void;
  onNotify: (msg: string, isError?: boolean) => void;
  t: Translator;
}) {
  const [xray, setXray] = useState<JobXrayResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const [confirmKind, setConfirmKind] = useState<"apply" | "revert" | null>(null);
  const [busy, setBusy] = useState(false);
  const [reworkSummary, setReworkSummary] = useState("");
  const [reworkResult, setReworkResult] = useState<SubmitReworkResult | null>(null);
  const [copiedRework, setCopiedRework] = useState(false);
  const [reloadTick, setReloadTick] = useState(0);

  const reloadXray = useCallback(() => setReloadTick((n) => n + 1), []);

  useEffect(() => {
    setReworkResult(null);
    setReworkSummary("");
  }, [selectedJobId]);

  useEffect(() => {
    if (!selectedJobId && jobs.length > 0) {
      onSelectJob(jobs[0].job_id);
    }
  }, [jobs, selectedJobId, onSelectJob]);

  useEffect(() => {
    if (!selectedJobId) {
      setXray(null);
      return;
    }
    let alive = true;
    setLoading(true);
    api
      .xray(selectedJobId)
      .then((res) => {
        if (!alive) return;
        setXray(res);
        setSelectedFile((prev) =>
          prev && res.files.some((f) => f.path === prev) ? prev : (res.files[0]?.path ?? null),
        );
      })
      .catch((err: Error) => {
        if (alive) onNotify(err.message, true);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [selectedJobId, jobs, reloadTick, onNotify]);

  const activeFile = xray?.files.find((f) => f.path === selectedFile) ?? xray?.files[0] ?? null;
  const overlapEntries = Object.entries(xray?.overlaps ?? {});
  const knownJobIds = useMemo(() => new Set(jobs.map((j) => j.job_id)), [jobs]);
  const xrayEvidenceCtx = useMemo(
    () => ({ knownJobIds, knownPaths: xray ? xray.files.map((f) => f.path) : undefined }),
    [knownJobIds, xray],
  );
  const allAnnotations = useMemo(() => xray?.annotations ?? [], [xray]);
  const openAnnotations = useMemo(() => allAnnotations.filter((a) => a.status === "open"), [allAnnotations]);
  const openBlockingCount = useMemo(
    () => openAnnotations.filter((a) => a.severity !== "P3").length,
    [openAnnotations],
  );
  const openAdvisoryCount = openAnnotations.length - openBlockingCount;
  const fileAnnotationCounts = useMemo(() => {
    const counts = new Map<string, { open: number; total: number }>();
    for (const ann of allAnnotations) {
      const cur = counts.get(ann.path) ?? { open: 0, total: 0 };
      cur.total += 1;
      if (ann.status === "open") cur.open += 1;
      counts.set(ann.path, cur);
    }
    return counts;
  }, [allAnnotations]);
  const activeFileAnnotations = useMemo(
    () => (activeFile ? allAnnotations.filter((a) => a.path === activeFile.path) : []),
    [allAnnotations, activeFile],
  );

  const isJobActive = Boolean(
    xray && ["queued", "running", "verifying", "reviewing", "fixing"].includes(xray.state),
  );
  const isJobTerminal = Boolean(xray && ["accepted", "reverted", "cancelled"].includes(xray.state));
  const submitDisabledReason = isJobActive
    ? t("annotDisabledRunning")
    : isJobTerminal
      ? t("annotDisabledTerminal")
      : "";

  const handleCreateAnnotation = useCallback(
    async (payload: {
      side: AnnotationSide;
      line: number;
      severity: AnnotationSeverity;
      behavior_tag: string;
      comment: string;
      line_excerpt: string;
    }): Promise<boolean> => {
      if (!selectedJobId || !activeFile) return false;
      setBusy(true);
      try {
        await api.createAnnotation(selectedJobId, {
          path: activeFile.path,
          side: payload.side,
          line: payload.line,
          severity: payload.severity,
          behavior_tag: payload.behavior_tag || undefined,
          comment: payload.comment,
          line_excerpt: payload.line_excerpt || undefined,
        });
        onNotify(t("actionSuccess"));
        reloadXray();
        return true;
      } catch (err) {
        onNotify((err as Error).message, true);
        return false;
      } finally {
        setBusy(false);
      }
    },
    [selectedJobId, activeFile, onNotify, reloadXray, t],
  );

  const handleDeleteAnnotation = useCallback(
    async (annotationId: string): Promise<void> => {
      if (!selectedJobId) return;
      setBusy(true);
      try {
        await api.deleteAnnotation(selectedJobId, annotationId);
        onNotify(t("actionSuccess"));
        reloadXray();
      } catch (err) {
        onNotify((err as Error).message, true);
      } finally {
        setBusy(false);
      }
    },
    [selectedJobId, onNotify, reloadXray, t],
  );

  const handleSubmitRework = async () => {
    if (!selectedJobId || openAnnotations.length === 0 || submitDisabledReason) return;
    setBusy(true);
    try {
      const res = await api.submitAnnotationRework(selectedJobId, {
        summary: reworkSummary.trim() || undefined,
      });
      setReworkResult(res);
      setReworkSummary("");
      onNotify(t("annotReworkSubmitted"));
      reloadXray();
      onRefresh();
    } catch (err) {
      onNotify((err as Error).message, true);
      reloadXray();
    } finally {
      setBusy(false);
    }
  };

  const handleCopyReworkPrompt = async () => {
    if (!reworkResult?.rework_prompt) return;
    try {
      await navigator.clipboard.writeText(reworkResult.rework_prompt);
      setCopiedRework(true);
      window.setTimeout(() => setCopiedRework(false), 1600);
    } catch {
      // ignore clipboard errors
    }
  };

  const handleConfirmAction = async () => {
    if (!selectedJobId || !confirmKind) return;
    setBusy(true);
    try {
      if (confirmKind === "apply") {
        await api.applyJob(selectedJobId);
      } else {
        await api.revertJob(selectedJobId);
      }
      setConfirmKind(null);
      onNotify(t("actionSuccess"));
      onRefresh();
    } catch (err) {
      onNotify((err as Error).message, true);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="grid h-full min-h-0 grid-cols-1 gap-4 lg:grid-cols-[308px_minmax(0,1fr)]">
      {/* Left: Job list */}
      <section className="acrylic-pane flex min-h-0 flex-col rounded-2xl p-3.5">
        <div className="scroller flex-1 space-y-2 overflow-y-auto pr-1">
          {jobs.length === 0 ? (
            <div className="flex flex-col items-center justify-center px-4 py-12 text-center">
              <ShieldCheck className="mb-2 h-6 w-6 text-[var(--ink-muted)] opacity-60" />
              <div className="text-xs font-medium text-[var(--ink-secondary)]">{t("noJobs")}</div>
              <div className="mt-1 text-[11px] text-[var(--ink-muted)]">{t("noJobsHint")}</div>
            </div>
          ) : (
            jobs.map((job) => (
              <button
                key={job.job_id}
                type="button"
                data-active={job.job_id === selectedJobId}
                onClick={() => onSelectJob(job.job_id)}
                className="row-interactive w-full rounded-xl p-2.5 text-left"
              >
                <div className="flex items-center justify-between gap-2">
                  <span
                    title={job.job_id}
                    className="min-w-0 truncate font-mono-code text-xs font-semibold text-[var(--ink-primary)]"
                  >
                    {job.job_id}
                  </span>
                  <div className="flex shrink-0 items-center gap-1">
                    {(() => {
                      const sm = getStuckMinutes(
                        job.state,
                        job.updated_at || job.created_at,
                        nowMs,
                        undefined,
                        job.worker_alive,
                      );
                      return sm !== null ? (
                        <Badge tone="err" className="px-1.5 py-0 text-[10px]">
                          {t.stuck(sm)}
                        </Badge>
                      ) : null;
                    })()}
                    <Badge tone={stateTone(job.state)} title={job.state}>
                      {t.state(job.state)}
                    </Badge>
                  </div>
                </div>
                {job.task && (
                  <p className="mt-1 line-clamp-2 text-[11px] text-[var(--ink-secondary)]">{job.task}</p>
                )}
                <div className="mt-1.5 flex items-center justify-between gap-2 text-[11px] text-[var(--ink-muted)] tabular-nums">
                  <span className="truncate">{job.backend || "—"}</span>
                  <span className="shrink-0">{shortTime(job.updated_at || job.created_at)}</span>
                </div>
              </button>
            ))
          )}
        </div>
      </section>

      {/* Right: Gate evidence & diff */}
      <section className="acrylic-pane flex min-h-0 flex-col rounded-2xl p-5">
        {!xray ? (
          loading ? (
            <div className="space-y-3 p-2">
              <div className="rp-skeleton h-6 w-2/5" />
              <div className="grid grid-cols-2 gap-3">
                <div className="rp-skeleton h-20 w-full" />
                <div className="rp-skeleton h-20 w-full" />
              </div>
              <div className="rp-skeleton h-56 w-full" />
            </div>
          ) : (
            <div className="flex flex-1 flex-col items-center justify-center text-center text-sm text-[var(--ink-muted)]">
              <FileDiff className="mb-2 h-8 w-8 opacity-40" />
              <p>{t("selectJob")}</p>
            </div>
          )
        ) : (
          <div key={xray.job_id} className="panel-enter scroller flex-1 space-y-4 overflow-y-auto pr-1">
            {/* Header & actions */}
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border-subtle)] pb-3">
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                <h2 className="wrap-anywhere font-mono-code text-base font-semibold text-[var(--ink-primary)]">
                  {xray.job_id}
                </h2>
                <Badge tone={stateTone(xray.gate_state)} title={xray.gate_state}>
                  {xray.gate_state === "PASS" ? (
                    <CheckCircle2 className="h-3 w-3" />
                  ) : (
                    <ShieldAlert className="h-3 w-3" />
                  )}
                  {t("gatePrefix")}: {t.state(xray.gate_state)}
                </Badge>
                <Badge tone={stateTone(xray.state)} title={xray.state}>
                  {t.state(xray.state)}
                </Badge>
                <Badge tone="neutral">
                  {t("filesChanged")}: {t.num(xray.file_count, 0)}
                </Badge>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setConfirmKind("apply")}
                  className="btn-primary inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium"
                >
                  <GitMerge className="h-3.5 w-3.5" />
                  {t("applyPatch")}
                </button>
                <button
                  type="button"
                  onClick={() => setConfirmKind("revert")}
                  className="btn-danger inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium"
                >
                  <RotateCcw className="h-3.5 w-3.5" />
                  {t("revertJob")}
                </button>
              </div>
            </div>

            {/* Scope & Alerts */}
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
              <div className="acrylic-inset space-y-2 rounded-xl p-3 text-xs">
                <div className="flex flex-wrap items-center gap-1.5">
                  <span className="text-[11px] font-medium text-[var(--ink-muted)]">{t("gateAllow")}:</span>
                  {xray.gate_details.allow_globs.length > 0 ? (
                    xray.gate_details.allow_globs.map((g) => (
                      <span
                        key={g}
                        className="pill-accent wrap-anywhere rounded-md px-1.5 py-0.5 font-mono-code text-[10px]"
                      >
                        {g}
                      </span>
                    ))
                  ) : (
                    <span className="text-[var(--ink-muted)]">*</span>
                  )}
                </div>
                {xray.gate_details.deny_globs.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="text-[11px] font-medium text-[var(--ink-muted)]">{t("gateDeny")}:</span>
                    {xray.gate_details.deny_globs.map((g) => (
                      <span
                        key={g}
                        className="pill-err wrap-anywhere rounded-md px-1.5 py-0.5 font-mono-code text-[10px]"
                      >
                        {g}
                      </span>
                    ))}
                  </div>
                )}
              </div>

              {(xray.reviews.blocking.length > 0 || xray.reviews.advisory.length > 0) && (
                <div className="acrylic-inset space-y-1.5 rounded-xl p-3.5 text-[13px]">
                  {xray.reviews.blocking.length > 0 && (
                    <div>
                      <div className="text-[11px] font-semibold text-[var(--err-ink)]">{t("blockingFindings")}</div>
                      <ul className="mt-1 space-y-1 text-[var(--err-ink)]">
                        {xray.reviews.blocking.map((item, i) => (
                          <li key={i} className="wrap-anywhere flex flex-wrap items-start gap-1.5">
                            <span className="min-w-0 flex-1">• {item}</span>
                            <EvidenceBadge
                              check={checkFindingEvidence(item, xrayEvidenceCtx)}
                              t={t}
                              className="mt-0.5 px-1.5 py-0 text-[10px]"
                            />
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  {xray.reviews.advisory.length > 0 && (
                    <div>
                      <div className="text-[11px] font-semibold text-[var(--ink-secondary)]">
                        {t("advisoryFindings")}
                      </div>
                      <ul className="mt-1 space-y-1 text-[var(--ink-secondary)]">
                        {xray.reviews.advisory.map((item, i) => (
                          <li key={i} className="wrap-anywhere flex flex-wrap items-start gap-1.5">
                            <span className="min-w-0 flex-1">• {item}</span>
                            <EvidenceBadge
                              check={checkFindingEvidence(item, xrayEvidenceCtx)}
                              t={t}
                              className="mt-0.5 px-1.5 py-0 text-[10px]"
                            />
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </div>
              )}
            </div>

            {xray.gate_details.violations.length > 0 && (
              <div className="pill-err space-y-1 rounded-xl p-3.5 text-[13px]">
                <div className="flex items-center gap-1.5 font-semibold">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                  {t("gateViolations")}
                </div>
                <ul className="list-disc space-y-0.5 pl-4">
                  {xray.gate_details.violations.map((v, i) => (
                    <li key={i} className="wrap-anywhere">
                      {v}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            {overlapEntries.length > 0 && (
              <div className="pill-warn space-y-1 rounded-xl p-3.5 text-[13px]">
                <div className="flex items-center gap-1.5 font-semibold">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                  {t("overlapsTitle")}
                </div>
                {overlapEntries.map(([file, ids]) => (
                  <div key={file} className="wrap-anywhere font-mono-code text-[11px]">
                    {file} ← {ids.join(", ")}
                  </div>
                ))}
              </div>
            )}

            {/* Inline Annotations & Blocking Rework Bar */}
            {(openAnnotations.length > 0 || reworkResult) && (
              <div className="acrylic-inset panel-enter space-y-2.5 rounded-xl p-3.5 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="inline-flex items-center gap-1.5 font-semibold text-[var(--ink-primary)]">
                      <MessageSquarePlus className="h-3.5 w-3.5 text-[var(--accent-ink)]" />
                      {t("annotBarTitle")}
                    </span>
                    {openAnnotations.length > 0 && (
                      <Badge tone={openBlockingCount > 0 ? "err" : "accent"}>
                        {t.annotCounts(openAnnotations.length, openBlockingCount, openAdvisoryCount)}
                      </Badge>
                    )}
                  </div>
                  {openAnnotations.length > 0 && (
                    <button
                      type="button"
                      disabled={busy || Boolean(submitDisabledReason)}
                      title={submitDisabledReason || undefined}
                      onClick={() => void handleSubmitRework()}
                      className="btn-primary inline-flex items-center gap-1.5 rounded-xl px-3.5 py-1.5 text-xs font-medium"
                    >
                      <Send className="h-3.5 w-3.5" />
                      {t("annotSubmitRework")}
                    </button>
                  )}
                </div>

                {openAnnotations.length > 0 && (
                  <input
                    type="text"
                    value={reworkSummary}
                    onChange={(e) => setReworkSummary(e.target.value)}
                    placeholder={t("annotSummaryPlaceholder")}
                    className="field-acrylic w-full rounded-xl px-3 py-1.5 text-xs text-[var(--ink-primary)]"
                  />
                )}

                {reworkResult && (
                  <div className="space-y-2 rounded-xl border border-[var(--accent-border)] bg-[var(--acrylic-strong)] p-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <Badge tone="ok">{t("annotReworkSubmitted")}</Badge>
                        <span className="font-mono-code text-[11px] text-[var(--ink-muted)]">
                          {reworkResult.review_id}
                        </span>
                      </div>
                      {reworkResult.rework_prompt && (
                        <button
                          type="button"
                          onClick={() => void handleCopyReworkPrompt()}
                          className="btn-acrylic inline-flex items-center gap-1.5 rounded-xl px-3 py-1 text-xs font-medium text-[var(--ink-primary)]"
                        >
                          <span className="copy-morph-wrap" aria-hidden="true">
                            <Copy className="copy-morph-icon h-3 w-3" data-shown={!copiedRework} />
                            <Check className="copy-morph-icon h-3 w-3 text-[var(--ok-ink)]" data-shown={copiedRework} />
                          </span>
                          {copiedRework ? t("copied") : t("annotCopyPrompt")}
                        </button>
                      )}
                    </div>
                    {reworkResult.rework_prompt ? (
                      <pre className="scroller max-h-40 overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--acrylic-inset)] p-2.5 font-mono-code text-[11.5px] leading-relaxed text-[var(--ink-primary)]">
                        {reworkResult.rework_prompt}
                      </pre>
                    ) : (
                      <p className="text-[12px] text-[var(--ink-secondary)]">{t("annotAdvisoryOnlyNote")}</p>
                    )}
                  </div>
                )}
              </div>
            )}

            {/* File list + DiffViewer */}
            {xray.files.length === 0 ? (
              <p className="py-8 text-center text-xs text-[var(--ink-muted)]">{t("noPatchFiles")}</p>
            ) : (
              <div className="grid grid-cols-1 gap-3 2xl:grid-cols-[220px_minmax(0,1fr)]">
                <div className="space-y-1">
                  {xray.files.map((file) => {
                    const fCount = fileAnnotationCounts.get(file.path);
                    return (
                      <button
                        key={file.path}
                        type="button"
                        data-active={activeFile?.path === file.path}
                        onClick={() => setSelectedFile(file.path)}
                        className="row-interactive w-full rounded-xl p-2 text-left"
                      >
                        <div className="flex items-center justify-between gap-1.5">
                          <div title={file.path} className="min-w-0 truncate font-mono-code text-xs text-[var(--ink-primary)]">
                            {file.path}
                          </div>
                          {fCount && fCount.total > 0 && (
                            <Badge tone={fCount.open > 0 ? "accent" : "neutral"} className="shrink-0 px-1.5 py-0 text-[10px]">
                              {fCount.open > 0 ? fCount.open : fCount.total}
                            </Badge>
                          )}
                        </div>
                        <div className="mt-1 flex items-center justify-between gap-2 text-[10px]">
                          <Badge
                            tone={file.scope === "allowed" ? "ok" : file.scope === "denied" ? "err" : "warn"}
                            title={file.scope}
                          >
                            {t.state(file.scope)}
                          </Badge>
                          <span className="shrink-0 font-mono-code tabular-nums">
                            <span className="text-[var(--ok-ink)]">+{file.added}</span>{" "}
                            <span className="text-[var(--err-ink)]">-{file.removed}</span>
                          </span>
                        </div>
                      </button>
                    );
                  })}
                </div>
                <div className="min-w-0">
                  {activeFile && (
                    <DiffViewer
                      hunks={activeFile.hunks}
                      title={activeFile.path}
                      t={t}
                      annotations={activeFileAnnotations}
                      onCreateAnnotation={handleCreateAnnotation}
                      onDeleteAnnotation={handleDeleteAnnotation}
                      annotatingBusy={busy}
                    />
                  )}
                </div>
              </div>
            )}
          </div>
        )}
      </section>

      <ModalDialog
        open={confirmKind !== null}
        onClose={() => setConfirmKind(null)}
        title={confirmKind === "apply" ? t("confirmApplyTitle") : t("confirmRevertTitle")}
        closeLabel={t("close")}
      >
        <div className="space-y-4">
          <p className="text-xs leading-relaxed text-[var(--ink-secondary)]">
            {confirmKind === "apply" ? t("confirmApplyBody") : t("confirmRevertBody")}
          </p>
          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setConfirmKind(null)}
              className="btn-acrylic rounded-xl px-3.5 py-1.5 text-xs font-medium"
            >
              {t("cancel")}
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={handleConfirmAction}
              className={`rounded-xl px-4 py-1.5 text-xs font-medium ${
                confirmKind === "apply" ? "btn-primary" : "btn-danger"
              }`}
            >
              {t("confirm")}
            </button>
          </div>
        </div>
      </ModalDialog>
    </div>
  );
}
