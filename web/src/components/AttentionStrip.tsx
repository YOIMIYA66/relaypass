import { AlertTriangle, Clock, Eye, Scale, ShieldCheck, XCircle } from "lucide-react";
import type { AttentionItem, AttentionKind } from "../attention";
import type { Translator } from "../i18n";
import { Badge, type Tone } from "./Badge";

const KIND_TONE: Record<AttentionKind, Tone> = {
  decision: "accent",
  approval: "warn",
  failure: "err",
  review: "warn",
  stuck: "err",
};

function kindIcon(kind: AttentionKind) {
  const cls = "h-3 w-3 shrink-0";
  if (kind === "decision") return <Scale className={cls} />;
  if (kind === "approval") return <ShieldCheck className={cls} />;
  if (kind === "failure") return <XCircle className={cls} />;
  if (kind === "stuck") return <Clock className={cls} />;
  return <Eye className={cls} />;
}

function kindLabel(kind: AttentionKind, t: Translator, stuckMinutes?: number, workerDead?: boolean): string {
  if (kind === "decision") return t("attnDecision");
  if (kind === "approval") return t("attnApproval");
  if (kind === "failure") return t("attnFailure");
  if (kind === "stuck") return workerDead ? t("attnDead") : t.stuck(stuckMinutes ?? 0);
  return t("attnReview");
}

export function AttentionStrip({
  items,
  total,
  onSelect,
  t,
}: {
  items: readonly AttentionItem[];
  total: number;
  onSelect: (item: AttentionItem) => void;
  t: Translator;
}) {
  if (items.length === 0) return null;
  const overflow = Math.max(0, total - items.length);

  return (
    <section
      aria-label={t("attnTitle")}
      className="acrylic-pane flex shrink-0 items-center gap-2 rounded-2xl px-3.5 py-2"
    >
      <span className="inline-flex shrink-0 items-center gap-1 text-[11px] font-semibold text-[var(--ink-secondary)]">
        <AlertTriangle className="h-3.5 w-3.5 text-[var(--warn-ink)]" />
        <span className="hidden sm:inline">{t("attnTitle")}</span>
      </span>
      <div className="scroller flex min-w-0 flex-1 items-center gap-1.5 overflow-x-auto py-0.5">
        {items.map((item) => (
          <button
            key={item.id}
            type="button"
            onClick={() => onSelect(item)}
            title={item.label}
            className="btn-acrylic inline-flex max-w-[260px] shrink-0 items-center gap-1.5 rounded-full py-0.5 pl-1 pr-2.5 text-left text-[11.5px] text-[var(--ink-primary)]"
          >
            <Badge tone={KIND_TONE[item.kind]} className="px-1.5 py-0 text-[10px]">
              {kindIcon(item.kind)}
              {kindLabel(item.kind, t, item.stuckMinutes, item.workerDead)}
            </Badge>
            <span className="truncate">{item.label}</span>
          </button>
        ))}
        {overflow > 0 && (
          <span className="shrink-0 font-mono-code text-[11px] text-[var(--ink-muted)] tabular-nums">
            +{overflow}
          </span>
        )}
      </div>
    </section>
  );
}
