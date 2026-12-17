import { useEffect, useState } from "react";
import { Activity } from "lucide-react";
import { api } from "../api";
import { Badge, stateTone } from "../components/Badge";
import { formatDuration, formatRate, type I18nKey } from "../i18n";
import type { TelemetryResponse } from "../types";

function BarSvg({ pct, tone }: { pct: number; tone: "accent" | "ok" | "warn" | "err" | "muted" }) {
  const clamped = Math.max(0, Math.min(100, Number.isFinite(pct) ? pct : 0));
  const barCls =
    tone === "ok"
      ? "chart-bar-ok"
      : tone === "warn"
        ? "chart-bar-warn"
        : tone === "err"
          ? "chart-bar-err"
          : tone === "muted"
            ? "chart-bar-muted"
            : "chart-bar-accent";
  return (
    <svg viewBox="0 0 100 7" preserveAspectRatio="none" className="h-2 w-full rounded-full overflow-hidden">
      <rect x="0" y="0" width="100" height="7" rx="3.5" className="chart-track" />
      {clamped > 0 && <rect x="0" y="0" width={clamped} height="7" rx="3.5" className={`${barCls} chart-bar-anim`} />}
    </svg>
  );
}

export function TelemetryView({
  revision,
  onNotify,
  t,
}: {
  revision: number;
  onNotify: (msg: string, isError?: boolean) => void;
  t: (k: I18nKey) => string;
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

  const summary = data?.summary;
  const statesEntries = Object.entries(summary?.states ?? {}).sort((a, b) => b[1] - a[1]);
  const totalStates = statesEntries.reduce((acc, [, n]) => acc + n, 0) || 1;

  return (
    <div className="scroller flex h-full min-h-0 flex-col gap-4 overflow-y-auto pr-1">
      {/* Filter strip */}
      <div className="acrylic-pane flex flex-wrap items-center justify-between gap-3 rounded-2xl px-4 py-3">
        <div className="inline-flex rounded-xl border border-[var(--border-subtle)] bg-[var(--acrylic-inset)] p-1 text-xs">
          {(
            [
              ["7", t("telemetryWindow7")],
              ["30", t("telemetryWindow30")],
              ["90", t("telemetryWindow90")],
              ["all", t("telemetryWindowAll")],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setDays(key)}
              className={`seg-btn rounded-lg px-3 py-1 font-medium ${
                days === key ? "pill-accent" : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        <select
          value={backend}
          onChange={(e) => setBackend(e.target.value)}
          aria-label={t("allBackends")}
          className="input-acrylic rounded-xl px-3 py-1.5 text-xs"
        >
          <option value="">{t("allBackends")}</option>
          {allBackends.map((b) => (
            <option key={b} value={b}>
              {b}
            </option>
          ))}
        </select>
      </div>

      {!summary || (summary.total_jobs ?? 0) === 0 ? (
        <div className="acrylic-pane flex flex-1 flex-col items-center justify-center rounded-2xl py-16 text-center">
          <Activity className="mb-2 h-8 w-8 text-[var(--ink-muted)] opacity-45" />
          <p className="text-sm text-[var(--ink-muted)]">{t("noTelemetry")}</p>
        </div>
      ) : (
        <>
          {/* KPI Row */}
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            {[
              [t("kpiJobs"), `${summary.total_jobs ?? 0} (${summary.total_rounds ?? 0} rds)`],
              [t("kpiFirstPass"), formatRate(summary.first_pass_rate)],
              [t("kpiGatePass"), formatRate(summary.gate_pass_rate)],
              [t("kpiRework"), formatRate(summary.rework_rate)],
              [t("kpiMedianDur"), formatDuration(summary.median_duration_ms)],
              [t("kpiAvgDur"), formatDuration(summary.avg_duration_ms)],
              [
                t("kpiCredits"),
                summary.total_credits !== null && summary.total_credits !== undefined
                  ? String(summary.total_credits)
                  : "—",
              ],
              [
                t("kpiCost"),
                summary.total_cost_usd !== null && summary.total_cost_usd !== undefined
                  ? `$${summary.total_cost_usd.toFixed(4)}`
                  : "—",
              ],
            ].map(([label, value]) => (
              <div key={label} className="acrylic-pane acrylic-card-hover rounded-2xl p-4">
                <div className="text-xs text-[var(--ink-muted)]">{label}</div>
                <div className="mt-1.5 text-xl font-semibold tracking-tight text-[var(--ink-primary)] tabular-nums">
                  {value}
                </div>
              </div>
            ))}
          </div>

          {/* Two chart panes */}
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <section className="acrylic-pane rounded-2xl p-4 space-y-3">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--ink-muted)]">
                {t("stateDistribution")}
              </h3>
              <div className="space-y-2.5">
                {statesEntries.map(([st, count]) => {
                  const pct = (count / totalStates) * 100;
                  const tone = stateTone(st);
                  return (
                    <div key={st} className="space-y-1">
                      <div className="flex items-center justify-between text-xs tabular-nums">
                        <Badge tone={tone}>{st}</Badge>
                        <span className="text-[var(--ink-secondary)]">
                          {count} ({pct.toFixed(0)}%)
                        </span>
                      </div>
                      <BarSvg pct={pct} tone={tone === "neutral" ? "muted" : tone} />
                    </div>
                  );
                })}
              </div>
            </section>

            <section className="acrylic-pane rounded-2xl p-4 space-y-3">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--ink-muted)]">
                {t("topGateRejections")}
              </h3>
              {data.gate_rejections.length === 0 ? (
                <p className="py-8 text-center text-xs text-[var(--ink-muted)]">{t("noGateRejections")}</p>
              ) : (
                <div className="space-y-2.5">
                  {data.gate_rejections.map((row) => (
                    <div key={row.category} className="space-y-1">
                      <div className="flex items-center justify-between gap-2 text-xs tabular-nums">
                        <span className="truncate font-mono-code text-[var(--ink-primary)]">{row.category}</span>
                        <span className="shrink-0 text-[var(--ink-secondary)]">
                          {row.count} ({row.percentage.toFixed(0)}%)
                        </span>
                      </div>
                      <BarSvg pct={row.percentage} tone="err" />
                    </div>
                  ))}
                </div>
              )}
            </section>
          </div>

          {/* Backend table */}
          <section className="acrylic-pane rounded-2xl p-4 space-y-3">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--ink-muted)]">
              {t("backendBreakdown")}
            </h3>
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
                      row.total_credits !== null ? `${row.total_credits} cr` : null,
                      row.total_cost_usd !== null ? `$${row.total_cost_usd.toFixed(4)}` : null,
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
                        <td className="py-2.5 pr-3 tabular-nums">{row.jobs ?? "—"}</td>
                        <td className="py-2.5 pr-3 tabular-nums">{row.rounds ?? "—"}</td>
                        <td className="py-2.5 pr-3 tabular-nums">{formatRate(row.gate_pass_rate)}</td>
                        <td className="py-2.5 pr-3 tabular-nums">{formatDuration(row.avg_duration_ms)}</td>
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
