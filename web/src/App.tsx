import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  FolderGit2,
  GitBranch,
  Inbox,
  MessageSquare,
  Monitor,
  Moon,
  Radio,
  RefreshCw,
  Search,
  ShieldCheck,
  Sun,
} from "lucide-react";
import { api, bootstrapSession } from "./api";
import { Badge } from "./components/Badge";
import { CommandPalette } from "./components/CommandPalette";
import { createTranslator, detectInitialLocale } from "./i18n";
import type {
  InboxTicket,
  Locale,
  RepoFilterItem,
  SnapshotJob,
  ThemeMode,
  ThreadSummary,
  TunnelStatus,
  ViewKey,
} from "./types";
import { InboxView } from "./views/InboxView";
import { LineageView } from "./views/LineageView";
import { TelemetryView } from "./views/TelemetryView";
import { ThreadsView } from "./views/ThreadsView";
import { XrayView } from "./views/XrayView";

function detectInitialTheme(): ThemeMode {
  try {
    const saved = window.localStorage.getItem("relaypass.ui.theme");
    if (saved === "light" || saved === "dark" || saved === "system") return saved;
  } catch {
    // ignore storage errors
  }
  return "system";
}

export function App() {
  const isCompact = useMemo(() => {
    const params = new URLSearchParams(window.location.search);
    return params.get("mode") === "compact";
  }, []);

  const [locale, setLocale] = useState<Locale>(detectInitialLocale);
  const [theme, setTheme] = useState<ThemeMode>(detectInitialTheme);
  const [view, setView] = useState<ViewKey>("threads");
  const [ready, setReady] = useState(false);
  const [sseConnected, setSseConnected] = useState(false);
  const [revision, setRevision] = useState(0);
  const lastSseRev = useRef<string | null>(null);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [refreshSpin, setRefreshSpin] = useState(false);
  const [toast, setToast] = useState<{ msg: string; error?: boolean } | null>(null);
  const themeMounted = useRef(false);

  // Shared domain data
  const [threads, setThreads] = useState<ThreadSummary[]>([]);
  const [repos, setRepos] = useState<RepoFilterItem[]>([]);
  const [selectedThreadId, setSelectedThreadId] = useState<string | null>(null);
  const [threadQuery, setThreadQuery] = useState("");
  const [threadCwd, setThreadCwd] = useState("");
  const [threadState, setThreadState] = useState("");
  const [includeArchived, setIncludeArchived] = useState(false);

  const [inboxStatus, setInboxStatus] = useState<"pending" | "resolved" | "all">("pending");
  const [inboxTickets, setInboxTickets] = useState<InboxTicket[]>([]);
  const [pendingInboxCount, setPendingInboxCount] = useState(0);

  const [jobs, setJobs] = useState<SnapshotJob[]>([]);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [tunnel, setTunnel] = useState<TunnelStatus | null>(null);

  const t = useMemo(() => createTranslator(locale), [locale]);

  const notify = useCallback((msg: string, error = false) => {
    setToast({ msg, error });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const timer = window.setTimeout(() => setToast(null), 3200);
    return () => window.clearTimeout(timer);
  }, [toast]);

  // Apply theme attribute & persist (suppress transitions for 1 frame to prevent inverted-color flash)
  useEffect(() => {
    const root = document.documentElement;
    let raf1: number | null = null;
    let raf2: number | null = null;
    if (themeMounted.current) {
      root.setAttribute("data-theme-switching", "");
      raf1 = window.requestAnimationFrame(() => {
        raf2 = window.requestAnimationFrame(() => {
          root.removeAttribute("data-theme-switching");
        });
      });
    } else {
      themeMounted.current = true;
    }
    if (theme === "system") {
      root.removeAttribute("data-theme");
    } else {
      root.setAttribute("data-theme", theme);
    }
    try {
      window.localStorage.setItem("relaypass.ui.theme", theme);
    } catch {
      // ignore
    }
    return () => {
      if (raf1 !== null) window.cancelAnimationFrame(raf1);
      if (raf2 !== null) window.cancelAnimationFrame(raf2);
      root.removeAttribute("data-theme-switching");
    };
  }, [theme]);

  useEffect(() => {
    document.documentElement.lang = locale === "zh" ? "zh-CN" : "en";
    try {
      window.localStorage.setItem("relaypass.ui.locale", locale);
    } catch {
      // ignore
    }
  }, [locale]);

  // Global Cmd/Ctrl+K shortcut
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((prev) => !prev);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // Bootstrap session token once
  useEffect(() => {
    bootstrapSession()
      .then(() => setReady(true))
      .catch((err: Error) => notify(err.message, true));
  }, [notify]);

  // Subscribe to SSE state stream
  useEffect(() => {
    if (!ready) return;
    let source: EventSource | null = null;
    let retryTimer: number | null = null;
    let disposed = false;

    const connect = () => {
      if (disposed) return;
      source = new EventSource("/api/events");
      source.onopen = () => setSseConnected(true);
      source.addEventListener("state", (ev: MessageEvent) => {
        setSseConnected(true);
        try {
          const parsed = JSON.parse(String(ev.data)) as { revision?: string };
          const next = parsed.revision ?? null;
          if (lastSseRev.current === null) {
            lastSseRev.current = next;
            return;
          }
          if (next && next !== lastSseRev.current) {
            lastSseRev.current = next;
            setRevision((r) => r + 1);
          }
        } catch {
          setRevision((r) => r + 1);
        }
      });
      source.onerror = () => {
        setSseConnected(false);
        source?.close();
        if (!disposed) {
          retryTimer = window.setTimeout(connect, 2000);
        }
      };
    };
    connect();
    return () => {
      disposed = true;
      source?.close();
      if (retryTimer !== null) window.clearTimeout(retryTimer);
    };
  }, [ready]);

  // Load snapshot & tunnel status
  const loadCore = useCallback(async () => {
    if (!ready) return;
    try {
      const [snap, tun] = await Promise.all([api.snapshot(), api.tunnel()]);
      setJobs(snap.jobs);
      setPendingInboxCount(snap.inbox.length);
      setTunnel(tun);
      setSelectedJobId((prev) =>
        prev && snap.jobs.some((j) => j.job_id === prev) ? prev : (snap.jobs[0]?.job_id ?? null),
      );
    } catch (err) {
      notify((err as Error).message, true);
    }
  }, [ready, notify]);

  const loadThreads = useCallback(async () => {
    if (!ready) return;
    try {
      const res = await api.threads({
        query: threadQuery,
        cwd: threadCwd || undefined,
        state: threadState || undefined,
        include_archived: includeArchived,
        limit: 100,
      });
      setThreads(res.threads);
      setRepos(res.repos);
      setSelectedThreadId((prev) =>
        prev && res.threads.some((th) => th.thread_id === prev) ? prev : (res.threads[0]?.thread_id ?? null),
      );
    } catch (err) {
      notify((err as Error).message, true);
    }
  }, [ready, threadQuery, threadCwd, threadState, includeArchived, notify]);

  const loadInbox = useCallback(async () => {
    if (!ready) return;
    try {
      const res = await api.inbox(inboxStatus);
      setInboxTickets(res.inbox);
    } catch (err) {
      notify((err as Error).message, true);
    }
  }, [ready, inboxStatus, notify]);

  useEffect(() => {
    loadCore();
  }, [loadCore, revision]);

  useEffect(() => {
    loadThreads();
  }, [loadThreads, revision]);

  useEffect(() => {
    loadInbox();
  }, [loadInbox, revision]);

  const refreshAll = useCallback(() => {
    setRevision((r) => r + 1);
    setRefreshSpin(false);
    window.requestAnimationFrame(() => setRefreshSpin(true));
  }, []);

  const navItems: Array<{ key: ViewKey; label: string; count?: number; icon: typeof MessageSquare }> = [
    { key: "threads", label: t("navThreads"), count: threads.length, icon: MessageSquare },
    { key: "inbox", label: t("navInbox"), count: pendingInboxCount, icon: Inbox },
    { key: "xray", label: t("navXray"), count: jobs.length, icon: ShieldCheck },
    { key: "lineage", label: t("navLineage"), icon: GitBranch },
    { key: "telemetry", label: t("navTelemetry"), icon: Activity },
  ];

  const cycleTheme = () => {
    setTheme((prev) => (prev === "system" ? "light" : prev === "light" ? "dark" : "system"));
  };

  return (
    <div
      className={`flex h-full w-full flex-col gap-3 p-3 md:flex-row md:p-4 ${isCompact ? "compact-root" : ""}`}
    >
      {/* Left Frosted Acrylic Dock */}
      <aside className="acrylic-rail flex shrink-0 flex-col justify-between gap-4 rounded-2xl p-3 md:w-[244px]">
        <div className="space-y-4">
          {/* Brand header */}
          <div className="flex items-center justify-between gap-2 px-1.5 pt-0.5">
            <div className="flex items-center gap-2.5 min-w-0">
              <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-xl bg-[var(--accent)] text-white shadow-sm">
                <span className="font-mono-code text-xs font-bold tracking-tighter">RP</span>
              </div>
              <div className="min-w-0">
                <div className="flex items-center gap-1.5">
                  <span className="truncate text-sm font-semibold tracking-tight text-[var(--ink-primary)]">
                    relaypass
                  </span>
                  <span className="pill-accent rounded-md px-1.5 py-0.2 font-mono-code text-[10px] font-medium">
                    v2.2
                  </span>
                </div>
                <p className="hide-in-compact truncate text-[11px] text-[var(--ink-muted)]">{t("brandSub")}</p>
              </div>
            </div>
          </div>

          {/* Primary Navigation */}
          <nav aria-label="Primary" className="grid grid-cols-5 gap-1 md:grid-cols-1 md:space-y-1">
            {navItems.map((item) => {
              const Icon = item.icon;
              const active = view === item.key;
              return (
                <button
                  key={item.key}
                  type="button"
                  data-active={active}
                  onClick={() => setView(item.key)}
                  className="row-interactive nav-dock-item flex items-center justify-center gap-2.5 rounded-xl px-3 py-2 text-xs font-medium md:justify-between"
                >
                  <span className="flex items-center gap-2.5 truncate">
                    <Icon className={`h-4 w-4 shrink-0 ${active ? "text-[var(--accent)]" : "text-[var(--ink-muted)]"}`} />
                    <span className="hidden truncate md:inline">{item.label}</span>
                  </span>
                  {item.count !== undefined && (
                    <span
                      className={`hidden rounded-full px-1.5 py-0.2 text-[10px] font-semibold tabular-nums md:inline ${
                        active ? "pill-accent" : "pill-neutral"
                      }`}
                    >
                      {item.count}
                    </span>
                  )}
                </button>
              );
            })}
          </nav>
        </div>

        {/* Tunnel & Authorized Roots Dock */}
        <div className="hide-in-compact hidden md:block">
          <div className="acrylic-inset rounded-xl p-3 space-y-2.5">
            <div className="flex items-center justify-between gap-2">
              <span className="text-[11px] font-semibold text-[var(--ink-secondary)]">{t("tunnelDockTitle")}</span>
              <Badge tone={tunnel?.ready ? "ok" : tunnel?.configured ? "warn" : "neutral"}>
                {tunnel?.ready
                  ? t("tunnelOnline")
                  : tunnel?.configured
                    ? t("tunnelConfigured")
                    : t("tunnelOffline")}
              </Badge>
            </div>
            {tunnel?.task && tunnel.task !== "unavailable" && (
              <div className="flex items-center justify-between text-[11px] text-[var(--ink-muted)]">
                <span>{t("tunnelTask")}</span>
                <span className="font-mono-code text-[var(--ink-secondary)]">{tunnel.task}</span>
              </div>
            )}
            <div className="space-y-1">
              <div className="text-[10px] font-medium uppercase tracking-wider text-[var(--ink-muted)]">
                {t("tunnelRoots")} ({tunnel?.roots.length ?? 0})
              </div>
              {tunnel && tunnel.roots.length > 0 ? (
                <div className="space-y-1">
                  {tunnel.roots.slice(0, 5).map((r) => (
                    <button
                      key={r.path}
                      type="button"
                      onClick={() => {
                        setThreadCwd((prev) => (prev === r.path ? "" : r.path));
                        setView("threads");
                      }}
                      className={`row-interactive flex w-full items-center gap-1.5 rounded-lg px-2 py-1 text-left text-[11px] ${
                        threadCwd === r.path ? "pill-accent" : "text-[var(--ink-secondary)]"
                      }`}
                    >
                      <FolderGit2 className="h-3 w-3 shrink-0" />
                      <span className="truncate font-mono-code">{r.name || r.path}</span>
                    </button>
                  ))}
                </div>
              ) : (
                <div className="text-[11px] text-[var(--ink-muted)]">{t("tunnelNoRoots")}</div>
              )}
            </div>
          </div>
        </div>
      </aside>

      {/* Main Content Column */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-3">
        {/* Top Detached Acrylic Bar */}
        <header className="acrylic-pane flex shrink-0 flex-wrap items-center justify-between gap-2 rounded-2xl px-4 py-2.5">
          <div className="flex items-center gap-2.5">
            <h1 className="text-sm font-semibold tracking-tight text-[var(--ink-primary)]">
              {navItems.find((n) => n.key === view)?.label}
            </h1>
            <Badge tone={sseConnected ? "ok" : "warn"}>
              {sseConnected ? <span className="live-dot" aria-hidden="true" /> : <Radio className="h-2.5 w-2.5" />}
              {sseConnected ? t("sseLive") : t("sseOffline")}
            </Badge>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {/* Command Palette trigger */}
            <button
              type="button"
              onClick={() => setPaletteOpen(true)}
              className="btn-acrylic inline-flex items-center gap-2 rounded-xl px-3 py-1.5 text-xs text-[var(--ink-secondary)]"
            >
              <Search className="h-3.5 w-3.5" />
              <span className="hidden sm:inline">{t("cmdTrigger")}</span>
              <kbd className="rounded bg-[var(--acrylic-inset)] px-1.5 py-0.5 font-mono-code text-[10px] text-[var(--ink-muted)]">
                Ctrl K
              </kbd>
            </button>

            {/* Locale toggle */}
            <div className="inline-flex rounded-xl border border-[var(--border-subtle)] bg-[var(--acrylic-inset)] p-0.5 text-[11px] font-medium">
              <button
                type="button"
                onClick={() => setLocale("zh")}
                className={`seg-btn rounded-lg px-2 py-1 ${
                  locale === "zh" ? "pill-accent" : "text-[var(--ink-secondary)]"
                }`}
              >
                中文
              </button>
              <button
                type="button"
                onClick={() => setLocale("en")}
                className={`seg-btn rounded-lg px-2 py-1 ${
                  locale === "en" ? "pill-accent" : "text-[var(--ink-secondary)]"
                }`}
              >
                EN
              </button>
            </div>

            {/* Theme cycle button */}
            <button
              type="button"
              onClick={cycleTheme}
              title={theme === "light" ? t("themeLight") : theme === "dark" ? t("themeDark") : t("themeSystem")}
              className="btn-acrylic inline-flex items-center gap-1.5 rounded-xl px-2.5 py-1.5 text-xs text-[var(--ink-secondary)]"
            >
              {theme === "light" ? (
                <Sun className="h-3.5 w-3.5 text-[var(--accent)]" />
              ) : theme === "dark" ? (
                <Moon className="h-3.5 w-3.5 text-[var(--accent)]" />
              ) : (
                <Monitor className="h-3.5 w-3.5" />
              )}
              <span className="hidden sm:inline">
                {theme === "light" ? t("themeLight") : theme === "dark" ? t("themeDark") : t("themeSystem")}
              </span>
            </button>

            <button
              type="button"
              onClick={refreshAll}
              aria-label={t("refresh")}
              className="btn-acrylic inline-flex h-8 w-8 items-center justify-center rounded-xl text-[var(--ink-secondary)]"
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${refreshSpin ? "spin-once" : ""}`}
                onAnimationEnd={() => setRefreshSpin(false)}
              />
            </button>
          </div>
        </header>

        {/* Active View Surface */}
        <main className="min-h-0 flex-1">
          <div key={view} className="view-enter h-full min-h-0">
            {view === "threads" && (
            <ThreadsView
              threads={threads}
              repos={repos}
              selectedId={selectedThreadId}
              onSelect={setSelectedThreadId}
              query={threadQuery}
              onQueryChange={setThreadQuery}
              cwdFilter={threadCwd}
              onCwdChange={setThreadCwd}
              stateFilter={threadState}
              onStateChange={setThreadState}
              includeArchived={includeArchived}
              onIncludeArchivedChange={setIncludeArchived}
              onJumpJob={(jid) => {
                setSelectedJobId(jid);
                setView("xray");
              }}
              onRefresh={refreshAll}
              onNotify={notify}
              t={t}
            />
          )}
          {view === "inbox" && (
            <InboxView
              statusFilter={inboxStatus}
              onStatusFilterChange={setInboxStatus}
              tickets={inboxTickets}
              onJumpThread={(tid) => {
                setSelectedThreadId(tid);
                setView("threads");
              }}
              onJumpJob={(jid) => {
                setSelectedJobId(jid);
                setView("xray");
              }}
              onRefresh={refreshAll}
              onNotify={notify}
              t={t}
            />
          )}
          {view === "xray" && (
            <XrayView
              jobs={jobs}
              selectedJobId={selectedJobId}
              onSelectJob={setSelectedJobId}
              onRefresh={refreshAll}
              onNotify={notify}
              t={t}
            />
          )}
          {view === "lineage" && (
            <LineageView
              jobs={jobs}
              selectedJobId={selectedJobId}
              onSelectJob={setSelectedJobId}
              onNotify={notify}
              t={t}
            />
          )}
            {view === "telemetry" && <TelemetryView revision={revision} onNotify={notify} t={t} />}
          </div>
        </main>
      </div>

      {/* Command Palette */}
      <CommandPalette
        open={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        threads={threads}
        jobs={jobs}
        locale={locale}
        theme={theme}
        onNavigate={setView}
        onSelectThread={(tid) => {
          setSelectedThreadId(tid);
          setView("threads");
        }}
        onSelectJob={(jid, target) => {
          setSelectedJobId(jid);
          setView(target);
        }}
        onSetLocale={setLocale}
        onSetTheme={setTheme}
        t={t}
      />

      {/* Toast */}
      {toast && (
        <div
          key={toast.msg}
          role="status"
          className={`acrylic-strong toast-enter fixed bottom-4 right-4 z-50 rounded-xl px-4 py-2.5 text-xs font-medium ${
            toast.error ? "pill-err" : "pill-accent"
          }`}
        >
          {toast.msg}
        </div>
      )}
    </div>
  );
}
