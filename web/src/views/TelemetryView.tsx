import { useEffect, useMemo, useState } from "react";
import { Activity } from "lucide-react";
import { api } from "../api";
import { AcrylicSelect, type SelectOption } from "../components/AcrylicSelect";
import { Badge, stateTone } from "../components/Badge";
import { SegmentedControl } from "../components/SegmentedControl";
import { formatDuration, formatRate, type Translator } from "../i18n";
import type { TelemetryResponse } from "../types";

function PillProgress({
  pct,
  tone,
  label,
}: {
  pct: number;
  tone: "accent" | "ok" | "warn" | "err" | "muted";
  label: string;
}) {
  const clamped = Math.max(0, Math.min(100, Number.isFinite(pct) ? pct : 0));
  return (
    <progress
      value={clamped}
      max={100}
      aria-label={label}
      className={`rp-progress rp-progress-${tone}`}
    />
  );
}

export function TelemetryView({
  revision,
  onNotify,
  t,
}: {
  revision: number;
  onNotify: (msg: string, isError?: boolean) => void;
  t: Translator;
}) {
  const [days, setDays] = useState<"7" | "30" | "90" | "all">("30");
  const [backend, setBackend] = useState("");
  const [data, setData] = useState<TelemetryResponse | null>(null);
  const [allBackends, setAllBackends] = useState<string[]>([]);

  useEffect(() => {
    let alive = true;
    api
      .telemetry(days, backend || undefined)
      .then((res) => {
        if (!alive) return;
        setData(res);
        if (!backend) {
          setAllBackends(res.backends.map((b) => b.backend).filter(Boolean));
        }
      })
      .catch((err: Error) => {
        if (alive) onNotify(err.message, true);
      });
    return () => {
      alive = false;
    };
  }, [days, backend, revision, onNotify]);

  const windowOptions = useMemo(
    () => [
      { value: "7" as const, label: t("telemetryWindow7") },
      { value: "30" as const, label: t("telemetryWindow30") },
      { value: "90" as const, label: t("telemetryWindow90") },
      { value: "all" as const, label: t("telemetryWindowAll") },
    ],
    [t],
  );

  const backendOptions = useMemo<SelectOption[]>(
    () => [
      { value: "", label: t("allBackends") },
      ...allBackends.map((b) => ({ value: b, label: b })),
    ],
    [allBackends, t],
  );

  const summary = data?.summary;
  const statesEntries = Object.entries(summary?.states ?? {}).sort((a, b) => b[1] - a[1]);
  const totalStates = statesEntries.reduce((acc, [, n]) => acc + n, 0) || 1;

  return (
    <div className="scroller flex h-full min-h-0 flex-col gap-4 overflow-y-auto pr-1">
      {/* Filter strip */}
      <div className="acrylic-pane flex flex-wrap items-center justify-between gap-3 rounded-2xl px-4 py-3">
        <SegmentedControl options={windowOptions} value={days} onChange={setDays} size="sm" />
        <AcrylicSelect
          options={backendOptions}
          value={backend}
          onChange={setBackend}
          ariaLabel={t("allBackends")}
          align="right"
          className="w-44"
        />
      </div>

      {!summary || (summary.total_jobs ?? 0) === 0 ? (
        <div className="acrylic-pane flex flex-1 flex-col items-center justify-center rounded-2xl py-16 text-center">
          <Activity className="mb-2 h-8 w-8 text-[var(--ink-muted)] opacity-45" />
          <p className="text-sm text-[var(--ink-muted)]">{t("noTelemetry")}</p>
        </div>
      ) : (
        <>
          {/* KPI Row */}
          <div className="grid grid-cols-2 gap-3.5 lg:grid-cols-4">
            {[
              [
                t("kpiJobs"),
                `${t.num(summary.total_jobs ?? 0, 0)} (${t.rounds(summary.total_rounds ?? 0)})`,
              ],
              [t("kpiFirstPass"), formatRate(summary.first_pass_rate)],
              [t("kpiGatePass"), formatRate(summary.gate_pass_rate)],
              [t("kpiRework"), formatRate(summary.rework_rate)],
              [t("kpiMedianDur"), formatDuration(summary.median_duration_ms, t.locale)],
              [t("kpiAvgDur"), formatDuration(summary.avg_duration_ms, t.locale)],
              [t("kpiCredits"), t.num(summary.total_credits)],
              [t("kpiCost"), t.cost(summary.total_cost_usd)],
            ].map(([label, value]) => (
              <div key={label} className="acrylic-pane acrylic-card-hover rounded-2xl p-5">
                <div className="text-[12.5px] text-[var(--ink-muted)]">{label}</div>
                <div className="mt-2 text-[22px] font-semibold tracking-tight text-[var(--ink-primary)] tabular-nums">
                  {value}
                </div>
              </div>
            ))}
          </div>

          {/* Two distribution panes */}
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <section className="acrylic-pane space-y-4 rounded-2xl p-5">
              <h3 className="text-xs font-semibold text-[var(--ink-secondary)]">{t("stateDistribution")}</h3>
              <div className="space-y-3">
                {statesEntries.map(([st, count]) => {
                  const pct = (count / totalStates) * 100;
                  const tone = stateTone(st);
                  const stateLabel = t.state(st);
                  return (
                    <div key={st} className="space-y-1.5">
                      <div className="flex items-center justify-between gap-2 text-xs tabular-nums">
                        <Badge tone={tone} title={st}>
                          {stateLabel}
                        </Badge>
                        <span className="shrink-0 text-[var(--ink-secondary)]">
                          {t.num(count, 0)} ({pct.toFixed(0)}%)
                        </span>
                      </div>
                      <PillProgress
                        pct={pct}
                        tone={tone === "neutral" ? "muted" : tone}
                        label={`${stateLabel}: ${pct.toFixed(0)}%`}
                      />
                    </div>
                  );
                })}
              </div>
            </section>

            <section className="acrylic-pane space-y-4 rounded-2xl p-5">
              <h3 className="text-xs font-semibold text-[var(--ink-secondary)]">{t("topGateRejections")}</h3>
              {data.gate_rejections.length === 0 ? (
                <p className="py-8 text-center text-xs text-[var(--ink-muted)]">{t("noGateRejections")}</p>
              ) : (
                <div className="space-y-3">
                  {data.gate_rejections.map((row) => (
                    <div key={row.category} className="space-y-1.5">
                      <div className="flex items-center justify-between gap-2 text-xs tabular-nums">
                        <span
                          title={row.category}
                          className="min-w-0 truncate font-mono-code text-[var(--ink-primary)]"
                        >
                          {row.category}
                        </span>
                        <span className="shrink-0 text-[var(--ink-secondary)]">
                          {t.num(row.count, 0)} ({row.percentage.toFixed(0)}%)
                        </span>
                      </div>
                      <PillProgress
                        pct={row.percentage}
                        tone="err"
                        label={`${row.category}: ${row.percentage.toFixed(0)}%`}
                      />
                    </div>
                  ))}
                </div>
              )}
            </section>
          </div>

          {/* Backend table */}
          <section className="acrylic-pane space-y-3.5 rounded-2xl p-5">
            <h3 className="text-xs font-semibold text-[var(--ink-secondary)]">{t("backendBreakdown")}</h3>
            <div className="scroller overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead>
                  <tr className="border-b border-[var(--border-subtle)] text-[11px] text-[var(--ink-muted)]">
                    <th className="py-2 pr-3 font-medium">{t("colBackend")}</th>
                    <th className="py-2 pr-3 font-medium">{t("colModels")}</th>
                    <th className="py-2 pr-3 font-medium tabular-nums">{t("colJobs")}</th>
                    <th className="py-2 pr-3 font-medium tabular-nums">{t("colRounds")}</th>
                    <th className="py-2 pr-3 font-medium tabular-nums">{t("colGateRate")}</th>
                    <th className="py-2 pr-3 font-medium tabular-nums">{t("colAvgDur")}</th>
                    <th className="py-2 font-medium tabular-nums">{t("colSpend")}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--border-subtle)]">
                  {data.backends.map((row) => {
                    const spend = [
                      row.total_credits !== null ? t.credits(row.total_credits) : null,
                      row.total_cost_usd !== null ? t.cost(row.total_cost_usd) : null,
                    ]
                      .filter(Boolean)
                      .join(" / ");
                    return (
                      <tr key={row.backend}>
                        <td className="py-2.5 pr-3 font-mono-code font-semibold text-[var(--ink-primary)]">
                          {row.backend}
                        </td>
                        <td className="py-2.5 pr-3 text-[var(--ink-secondary)]">
                          {row.models.length > 0 ? row.models.join(", ") : "—"}
                        </td>
                        <td className="py-2.5 pr-3 tabular-nums">{t.num(row.jobs, 0)}</td>
                        <td className="py-2.5 pr-3 tabular-nums">{t.num(row.rounds, 0)}</td>
                        <td className="py-2.5 pr-3 tabular-nums">{formatRate(row.gate_pass_rate)}</td>
                        <td className="py-2.5 pr-3 tabular-nums">{formatDuration(row.avg_duration_ms, t.locale)}</td>
                        <td className="py-2.5 tabular-nums">{spend || "—"}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </div>
  );
}
