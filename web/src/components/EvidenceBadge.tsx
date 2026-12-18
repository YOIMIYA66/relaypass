import { AlertTriangle } from "lucide-react";
import type { EvidenceCheck } from "../evidence";
import type { Translator } from "../i18n";
import { Badge } from "./Badge";

export function EvidenceBadge({
  check,
  t,
  className,
}: {
  check: EvidenceCheck;
  t: Translator;
  className?: string;
}) {
  if (check.status === "cited") return null;
  if (check.status === "uncited") {
    return (
      <Badge tone="neutral" title={t("evidenceUncitedHint")} className={className}>
        {t("evidenceUncited")}
      </Badge>
    );
  }
  const list = check.unverified.map((r) => r.raw).join(", ");
  return (
    <Badge tone="warn" title={`${t("evidenceUnverifiedHint")}: ${list}`} className={className}>
      <AlertTriangle className="h-2.5 w-2.5 shrink-0" />
      {t("evidenceUnverified")}
    </Badge>
  );
}
