import { clsx } from "clsx";
import { ChevronRight, GitBranch, GitFork } from "lucide-react";
import type { Translator } from "../i18n";
import type { LineageWave } from "../lineage";
import type { LineageStage } from "../types";
import { Badge, stateTone, type Tone } from "./Badge";

const TONE_BORDER: Record<Tone, string> = {
  accent: "border-[var(--accent-border)]",
  ok: "border-[var(--ok-border)]",
  warn: "border-[var(--warn-border)]",
  err: "border-[var(--err-border)]",
  neutral: "border-[var(--border-strong)]",
};

function jumpToWave(waveId: string) {
  document.getElementById(waveId)?.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function DagNode({ stage, waveId, t }: { stage: LineageStage; waveId: string; t: Translator }) {
  const tone = TONE_BORDER[stateTone(stage.status)];
  const provider = stage.backend
    ? `${stage.backend}${stage.model ? ` / ${stage.model}` : ""}`
    : stage.model || "—";
  const roundLabel = stage.round !== null ? ` #${stage.round}` : "";
  return (
    <button
      type="button"
      onClick={() => jumpToWave(waveId)}
      title={`${t.tag(stage.kind)}${roundLabel} · ${provider}`}
      className={clsx(
        "acrylic-inset flex min-w-0 max-w-[220px] items-center gap-1.5 rounded-xl border px-2 py-1.5 text-left transition hover:bg-[var(--acrylic-hover)]",
        tone,
      )}
    >
      <Badge tone={stateTone(stage.kind)}>
        {t.tag(stage.kind)}
        {roundLabel}
      </Badge>
      <span className="min-w-0 truncate font-mono-code text-[11px] text-[var(--ink-secondary)]">
        {provider}
      </span>
    </button>
  );
}

export function LineageDag({ waves, t }: { waves: LineageWave[]; t: Translator }) {
  if (waves.length === 0) return null;
  return (
    <div className="acrylic-inset rounded-2xl p-3">
      <div className="mb-2 flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-[0.08em] text-[var(--ink-muted)]">
        <GitBranch className="h-3.5 w-3.5" />
        {t("lineageDagTitle")}
      </div>
      <div className="scroller flex items-center gap-1 overflow-x-auto pb-1">
        {waves.map((wave, waveIndex) => (
          <div key={wave.id} className="flex shrink-0 items-center gap-1">
            {wave.kind === "single" ? (
              <DagNode stage={wave.stage} waveId={wave.id} t={t} />
            ) : (
              <div
                title={t("lineageParallelReview")}
                className="acrylic-inset relative flex flex-col gap-1 rounded-xl border border-[var(--border-subtle)] p-1.5 pl-3"
              >
                <span
                  aria-hidden="true"
                  className="absolute bottom-3 left-[7px] top-3 w-px bg-[var(--border-strong)]"
                />
                <span className="mb-0.5 inline-flex items-center gap-1 self-start rounded-full border border-[var(--accent-border)] bg-[var(--accent-soft)] px-1.5 py-px text-[10px] font-semibold text-[var(--accent-ink)]">
                  <GitFork className="h-2.5 w-2.5" aria-hidden="true" />×{wave.stages.length}
                </span>
                {wave.stages.map((stage, stageIndex) => (
                  <DagNode key={`${wave.id}-${stageIndex}`} stage={stage} waveId={wave.id} t={t} />
                ))}
              </div>
            )}
            {waveIndex < waves.length - 1 && (
              <ChevronRight className="h-4 w-4 shrink-0 text-[var(--ink-muted)]" aria-hidden="true" />
            )}
          </div>
        ))}
      </div>
    </div>
  );
}
