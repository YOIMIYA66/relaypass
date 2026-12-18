import { Activity } from "lucide-react";
import type { ActiveWorkerItem } from "../attention";
import type { Translator } from "../i18n";
import { Badge } from "./Badge";

export function ActiveWorkersStrip({
  workers,
  onSelect,
  t,
}: {
  workers: readonly ActiveWorkerItem[];
  onSelect: (worker: ActiveWorkerItem) => void;
  t: Translator;
}) {
  if (workers.length === 0) return null;

  return (
    <section
      aria-label={t("activeWorkersTitle")}
      className="acrylic-pane flex shrink-0 items-center gap-2 rounded-2xl px-3.5 py-2"
    >
      <span className="inline-flex shrink-0 items-center gap-1 text-[11px] font-semibold text-[var(--ink-secondary)]">
        <Activity className="h-3.5 w-3.5 text-[var(--accent)]" />
        <span className="hidden sm:inline">{t("activeWorkersTitle")}</span>
      </span>
      <div className="scroller flex min-w-0 flex-1 items-center gap-1.5 overflow-x-auto py-0.5">
        {workers.map((worker) => (
          <button
            key={worker.jobId}
            type="button"
            onClick={() => onSelect(worker)}
            title={worker.backend ? `${worker.label} · ${worker.backend}` : worker.label}
            className="btn-acrylic inline-flex max-w-[260px] shrink-0 items-center gap-1.5 rounded-full py-0.5 pl-2.5 pr-2.5 text-left text-[11.5px] text-[var(--ink-primary)]"
          >
            <span className="live-dot shrink-0 text-[var(--accent)]" aria-hidden="true" />
            <span className="truncate">{worker.label}</span>
            {worker.backend && (
              <Badge tone="neutral" className="px-1.5 py-0 text-[10px]">
                {worker.backend}
              </Badge>
            )}
            <span className="shrink-0 font-mono-code text-[10px] text-[var(--ink-muted)] tabular-nums">
              {t.elapsed(worker.elapsedMinutes)}
            </span>
          </button>
        ))}
      </div>
    </section>
  );
}
