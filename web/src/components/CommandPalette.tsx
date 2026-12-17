import { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  GitBranch,
  Inbox,
  Languages,
  MessageSquare,
  Moon,
  Search,
  ShieldCheck,
  Sun,
  X,
} from "lucide-react";
import type { Translator } from "../i18n";
import type { Locale, SnapshotJob, ThemeMode, ThreadSummary, ViewKey } from "../types";
import { ModalDialog } from "./ModalDialog";

interface PaletteItem {
  id: string;
  group: string;
  label: string;
  sub?: string;
  onSelect: () => void;
}

export function CommandPalette({
  open,
  onClose,
  threads,
  jobs,
  locale,
  theme,
  onNavigate,
  onSelectThread,
  onSelectJob,
  onSetLocale,
  onSetTheme,
  t,
}: {
  open: boolean;
  onClose: () => void;
  threads: ThreadSummary[];
  jobs: SnapshotJob[];
  locale: Locale;
  theme: ThemeMode;
  onNavigate: (view: ViewKey) => void;
  onSelectThread: (threadId: string) => void;
  onSelectJob: (jobId: string, view: "xray" | "lineage") => void;
  onSetLocale: (loc: Locale) => void;
  onSetTheme: (mode: ThemeMode) => void;
  t: Translator;
}) {
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (open) {
      setQuery("");
      setActiveIndex(0);
      setTimeout(() => inputRef.current?.focus(), 16);
    }
  }, [open]);

  const items = useMemo<PaletteItem[]>(() => {
    const list: PaletteItem[] = [
      { id: "v-threads", group: t("cmdViews"), label: t("navThreads"), sub: t("cmdSubHub"), onSelect: () => onNavigate("threads") },
      { id: "v-inbox", group: t("cmdViews"), label: t("navInbox"), sub: t("cmdSubInbox"), onSelect: () => onNavigate("inbox") },
      { id: "v-xray", group: t("cmdViews"), label: t("navXray"), sub: t("cmdSubXray"), onSelect: () => onNavigate("xray") },
      { id: "v-lineage", group: t("cmdViews"), label: t("navLineage"), sub: t("cmdSubLineage"), onSelect: () => onNavigate("lineage") },
      { id: "v-telemetry", group: t("cmdViews"), label: t("navTelemetry"), sub: t("cmdSubTelemetry"), onSelect: () => onNavigate("telemetry") },
      {
        id: "act-lang",
        group: t("cmdActions"),
        label: locale === "zh" ? "Switch to English (EN)" : "切换为中文 (ZH)",
        onSelect: () => onSetLocale(locale === "zh" ? "en" : "zh"),
      },
      {
        id: "act-theme",
        group: t("cmdActions"),
        label: theme === "dark" ? t("themeLight") : t("themeDark"),
        onSelect: () => onSetTheme(theme === "dark" ? "light" : "dark"),
      },
    ];
    for (const th of threads.slice(0, 20)) {
      list.push({
        id: `thr-${th.thread_id}`,
        group: t("cmdThreads"),
        label: th.title?.trim() || t("untitledThread"),
        sub: `${th.thread_id} · ${t.state(th.state)}`,
        onSelect: () => onSelectThread(th.thread_id),
      });
    }
    for (const job of jobs.slice(0, 20)) {
      list.push({
        id: `job-${job.job_id}`,
        group: t("cmdJobs"),
        label: job.job_id,
        sub: `${job.backend || "—"} · ${t.state(job.state)}`,
        onSelect: () => onSelectJob(job.job_id, "xray"),
      });
    }
    const q = query.trim().toLowerCase();
    if (!q) return list;
    return list.filter(
      (item) =>
        item.label.toLowerCase().includes(q) ||
        (item.sub && item.sub.toLowerCase().includes(q)) ||
        item.group.toLowerCase().includes(q),
    );
  }, [jobs, locale, onNavigate, onSelectJob, onSelectThread, onSetLocale, onSetTheme, query, t, theme, threads]);

  useEffect(() => {
    setActiveIndex(0);
  }, [query]);

  const safeIndex = items.length > 0 ? Math.min(activeIndex, items.length - 1) : 0;

  useEffect(() => {
    if (!open) return;
    const el = listRef.current?.querySelector<HTMLElement>(`[data-pal-idx="${safeIndex}"]`);
    el?.scrollIntoView({ block: "nearest" });
  }, [open, safeIndex]);

  const iconFor = (id: string) => {
    if (id === "v-threads" || id.startsWith("thr-")) return <MessageSquare className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />;
    if (id === "v-inbox") return <Inbox className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />;
    if (id === "v-xray" || id.startsWith("job-")) return <ShieldCheck className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />;
    if (id === "v-lineage") return <GitBranch className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />;
    if (id === "v-telemetry") return <Activity className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />;
    if (id === "act-lang") return <Languages className="h-3.5 w-3.5 shrink-0 text-[var(--ink-secondary)]" />;
    return theme === "dark" ? <Sun className="h-3.5 w-3.5 shrink-0" /> : <Moon className="h-3.5 w-3.5 shrink-0" />;
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    if (items.length === 0) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActiveIndex((prev) => (prev + 1) % items.length);
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActiveIndex((prev) => (prev - 1 + items.length) % items.length);
    } else if (e.key === "Enter") {
      e.preventDefault();
      const target = items[safeIndex];
      if (target) {
        target.onSelect();
        onClose();
      }
    }
  };

  return (
    <ModalDialog open={open} onClose={onClose} title={t("cmdTitle")} closeLabel={t("close")} instant>
      <div className="space-y-3">
        <div className="relative">
          <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-[var(--ink-muted)]" />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder={t("cmdPlaceholder")}
            className="input-acrylic w-full rounded-xl py-2 pl-9 pr-8 text-sm"
          />
          {query && (
            <button
              type="button"
              onClick={() => {
                setQuery("");
                inputRef.current?.focus();
              }}
              aria-label={t("clearSearch")}
              className="absolute right-2 top-2 inline-flex h-5 w-5 items-center justify-center rounded-md text-[var(--ink-muted)] hover:bg-[var(--acrylic-hover)] hover:text-[var(--ink-primary)]"
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </div>
        <div ref={listRef} className="scroller max-h-80 space-y-1 overflow-y-auto py-1 pr-1">
          {items.length === 0 ? (
            <p className="py-8 text-center text-xs text-[var(--ink-muted)]">{t("cmdNoMatch")}</p>
          ) : (
            items.map((item, idx) => (
              <button
                key={item.id}
                type="button"
                data-pal-idx={idx}
                data-active={idx === safeIndex}
                onMouseEnter={() => setActiveIndex(idx)}
                onClick={() => {
                  item.onSelect();
                  onClose();
                }}
                className="row-interactive flex w-full items-center justify-between gap-3 rounded-xl px-3 py-2 text-left"
              >
                <div className="flex min-w-0 items-center gap-2.5">
                  {iconFor(item.id)}
                  <div className="min-w-0">
                    <div className="truncate text-sm font-medium text-[var(--ink-primary)]">{item.label}</div>
                    {item.sub && (
                      <div className="truncate font-mono-code text-[11px] text-[var(--ink-muted)]">{item.sub}</div>
                    )}
                  </div>
                </div>
                <span className="shrink-0 text-[10px] font-medium text-[var(--ink-muted)]">{item.group}</span>
              </button>
            ))
          )}
        </div>
      </div>
    </ModalDialog>
  );
}
