import { useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  FileDiff,
  GitMerge,
  RotateCcw,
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
import type { JobXrayResponse, SnapshotJob } from "../types";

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
  }, [selectedJobId, jobs, onNotify]);

  const activeFile = xray?.files.find((f) => f.path === selectedFile) ?? xray?.files[0] ?? null;
  const overlapEntries = Object.entries(xray?.overlaps ?? {});
  const knownJobIds = useMemo(() => new Set(jobs.map((j) => j.job_id)), [jobs]);
  const xrayEvidenceCtx = useMemo(
    () => ({ knownJobIds, knownPaths: xray ? xray.files.map((f) => f.path) : undefined }),
    [knownJobIds, xray],
  );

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

            {/* File list + DiffViewer */}
            {xray.files.length === 0 ? (
              <p className="py-8 text-center text-xs text-[var(--ink-muted)]">{t("noPatchFiles")}</p>
            ) : (
              <div className="grid grid-cols-1 gap-3 xl:grid-cols-[240px_minmax(0,1fr)]">
                <div className="space-y-1">
                  {xray.files.map((file) => (
                    <button
                      key={file.path}
                      type="button"
                      data-active={activeFile?.path === file.path}
                      onClick={() => setSelectedFile(file.path)}
                      className="row-interactive w-full rounded-xl p-2 text-left"
                    >
                      <div title={file.path} className="truncate font-mono-code text-xs text-[var(--ink-primary)]">
                        {file.path}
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
                  ))}
                </div>
                <div className="min-w-0">
                  {activeFile && <DiffViewer hunks={activeFile.hunks} title={activeFile.path} t={t} />}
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
