import { useEffect, useMemo, useState } from "react";
import { Flame, GitBranch, RefreshCw } from "lucide-react";
import { api } from "../api";
import { Badge, stateTone } from "../components/Badge";
import { LineageDag } from "../components/LineageDag";
import { formatDuration, shortTime, type Translator } from "../i18n";
import { groupLineageWaves } from "../lineage";
import type { JobLineageResponse, LineageStage, SnapshotJob } from "../types";

function StageCard({
  stage,
  t,
  id,
  marker = true,
}: {
  stage: LineageStage;
  t: Translator;
  id?: string;
  marker?: boolean;
}) {
  return (
    <article id={id} className="acrylic-inset acrylic-card-hover relative rounded-2xl p-4">
      {marker && (
        <span className="absolute -left-[18px] top-4 h-2.5 w-2.5 rounded-full border-2 border-[var(--acrylic-strong)] bg-[var(--accent)]" />
      )}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge tone={stateTone(stage.kind)} title={stage.kind}>
            {t.tag(stage.kind)}
            {stage.round !== null ? ` #${stage.round}` : ""}
          </Badge>
          <Badge tone={stateTone(stage.status)} title={stage.status}>
            {t.state(stage.status)}
          </Badge>
          {stage.warm_rereview && (
            <Badge tone="accent">
              <Flame className="h-2.5 w-2.5" />
              {t("warmRereview")}
            </Badge>
          )}
          {stage.resumed_session && !stage.warm_rereview && (
            <Badge tone="neutral">
              <RefreshCw className="h-2.5 w-2.5" />
              {t("resumedSession")}
            </Badge>
          )}
          {stage.backend && (
            <span className="font-mono-code text-[11px] text-[var(--ink-secondary)]">
              {stage.backend}
              {stage.model ? ` / ${stage.model}` : ""}
            </span>
          )}
        </div>
        <div className="flex items-center gap-2 text-[11px] text-[var(--ink-muted)] tabular-nums">
          {stage.duration_ms !== null && <span>{formatDuration(stage.duration_ms, t.locale)}</span>}
          <span>{shortTime(stage.timestamp)}</span>
        </div>
      </div>
      {stage.summary && (
        <p className="wrap-anywhere mt-2 text-[13.5px] leading-[1.65] text-[var(--ink-primary)]">
          {stage.summary}
        </p>
      )}
      {stage.verification && (
        <div className="wrap-anywhere mt-1.5 text-xs text-[var(--ink-secondary)]">
          {t("verifyPrefix")}: {stage.verification}
        </div>
      )}
      {stage.gate_violations.length > 0 && (
        <ul className="mt-2 space-y-0.5 text-[13px] text-[var(--err-ink)]">
          {stage.gate_violations.map((v, i) => (
            <li key={i} className="wrap-anywhere">
              • {v}
            </li>
          ))}
        </ul>
      )}
      {stage.blocking.length > 0 && (
        <ul className="mt-2 space-y-0.5 text-[13px] text-[var(--err-ink)]">
          {stage.blocking.map((b, i) => (
            <li key={i} className="wrap-anywhere">
              • [{t("blockingTag")}] {b}
            </li>
          ))}
        </ul>
      )}
      {stage.advisory.length > 0 && (
        <ul className="mt-1.5 space-y-0.5 text-xs text-[var(--ink-muted)]">
          {stage.advisory.map((a, i) => (
            <li key={i} className="wrap-anywhere">
              • {a}
            </li>
          ))}
        </ul>
      )}
    </article>
  );
}

export function LineageView({
  jobs,
  selectedJobId,
  onSelectJob,
  onNotify,
  t,
}: {
  jobs: SnapshotJob[];
  selectedJobId: string | null;
  onSelectJob: (id: string) => void;
  onNotify: (msg: string, isError?: boolean) => void;
  t: Translator;
}) {
  const [lineage, setLineage] = useState<JobLineageResponse | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!selectedJobId && jobs.length > 0) {
      onSelectJob(jobs[0].job_id);
    }
  }, [jobs, selectedJobId, onSelectJob]);

  useEffect(() => {
    if (!selectedJobId) {
      setLineage(null);
      return;
    }
    let alive = true;
    setLoading(true);
    api
      .lineage(selectedJobId)
      .then((res) => {
        if (alive) setLineage(res);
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

  const firstPassLabel = (v: boolean | null) =>
    v === true ? t("yes") : v === false ? t("no") : t("unknown");

  const waves = useMemo(() => groupLineageWaves(lineage?.timeline ?? []), [lineage]);

  return (
    <div className="grid h-full min-h-0 grid-cols-1 gap-4 lg:grid-cols-[308px_minmax(0,1fr)]">
      {/* Left: Job list */}
      <section className="acrylic-pane flex min-h-0 flex-col rounded-2xl p-3.5">
        <div className="scroller flex-1 space-y-2 overflow-y-auto pr-1">
          {jobs.length === 0 ? (
            <div className="flex flex-col items-center justify-center px-4 py-12 text-center">
              <GitBranch className="mb-2 h-6 w-6 text-[var(--ink-muted)] opacity-60" />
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
                  <Badge tone={stateTone(job.state)} title={job.state}>
                    {t.state(job.state)}
                  </Badge>
                </div>
                <div className="mt-1.5 flex items-center justify-between gap-2 text-[11px] text-[var(--ink-muted)] tabular-nums">
                  <span className="truncate">{job.backend || "—"}</span>
                  <span className="shrink-0">{shortTime(job.updated_at || job.created_at)}</span>
                </div>
              </button>
            ))
          )}
        </div>
      </section>

      {/* Right: Lineage KPIs + Timeline */}
      <section className="acrylic-pane flex min-h-0 flex-col rounded-2xl p-5">
        {!lineage ? (
          loading ? (
            <div className="space-y-3 p-2">
              <div className="grid grid-cols-5 gap-2.5">
                <div className="rp-skeleton h-16 w-full" />
                <div className="rp-skeleton h-16 w-full" />
                <div className="rp-skeleton h-16 w-full" />
                <div className="rp-skeleton h-16 w-full" />
                <div className="rp-skeleton h-16 w-full" />
              </div>
              <div className="rp-skeleton h-28 w-full" />
              <div className="rp-skeleton h-28 w-full" />
            </div>
          ) : (
            <div className="flex flex-1 flex-col items-center justify-center text-center text-sm text-[var(--ink-muted)]">
              <GitBranch className="mb-2 h-8 w-8 opacity-40" />
              <p>{t("selectJob")}</p>
            </div>
          )
        ) : (
          <div key={lineage.job_id} className="panel-enter scroller flex-1 space-y-4 overflow-y-auto pr-1">
            <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-5">
              {[
                [t("lineageTotalRounds"), t.num(lineage.summary.total_rounds, 0)],
                [t("lineageRework"), t.num(lineage.summary.rework_rounds, 0)],
                [t("lineageFirstPass"), firstPassLabel(lineage.summary.first_pass)],
                [t("lineageExternalReviews"), t.num(lineage.summary.external_reviews_count, 0)],
              ].map(([label, val]) => (
                <div key={label} className="acrylic-inset rounded-xl p-3">
                  <div className="text-[11px] text-[var(--ink-muted)]">{label}</div>
                  <div className="mt-1 truncate text-base font-semibold tracking-tight text-[var(--ink-primary)] tabular-nums">
                    {val}
                  </div>
                </div>
              ))}
              <div className="acrylic-inset rounded-xl p-3">
                <div className="text-[11px] text-[var(--ink-muted)]">{t("lineageFinalState")}</div>
                <div className="mt-1.5">
                  <Badge
                    tone={stateTone(lineage.summary.final_state)}
                    title={lineage.summary.final_state || undefined}
                    className="max-w-full truncate"
                  >
                    {t.state(lineage.summary.final_state)}
                  </Badge>
                </div>
              </div>
            </div>

            {lineage.must_preserve.length > 0 && (
              <div className="acrylic-inset rounded-xl px-3 py-2.5">
                <div className="mb-1 text-xs font-semibold text-[var(--ink-secondary)]">{t("mustPreserve")}</div>
                <ul className="space-y-1 text-[13px] text-[var(--ink-secondary)]">
                  {lineage.must_preserve.map((pin, idx) => (
                    <li key={idx} className="wrap-anywhere">
                      • {pin}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            <LineageDag waves={waves} t={t} />

            <div className="relative space-y-3 pl-5 before:absolute before:bottom-2 before:left-2 before:top-2 before:w-px before:bg-[var(--border-strong)]">
              {waves.map((wave) =>
                wave.kind === "single" ? (
                  <StageCard key={wave.id} id={wave.id} stage={wave.stage} t={t} />
                ) : (
                  <div key={wave.id} id={wave.id} className="relative space-y-2">
                    <div className="flex items-center gap-1.5 text-xs font-semibold text-[var(--ink-secondary)]">
                      <GitBranch className="h-3.5 w-3.5 text-[var(--ink-muted)]" aria-hidden="true" />
                      <span>{t("lineageParallelReview")}</span>
                      <Badge tone="accent">×{wave.stages.length}</Badge>
                    </div>
                    <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                      {wave.stages.map((stage, idx) => (
                        <StageCard key={idx} stage={stage} t={t} marker={false} />
                      ))}
                    </div>
                  </div>
                ),
              )}
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
