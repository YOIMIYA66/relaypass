import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertCircle,
  CheckCircle2,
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
  X,
} from "lucide-react";
import { api, bootstrapSession } from "./api";
import {
  buildActiveWorkers,
  buildAttentionItems,
  isActiveJobState,
  type ActiveWorkerItem,
  type AttentionItem,
} from "./attention";
import { ActiveWorkersStrip } from "./components/ActiveWorkersStrip";
import { AttentionStrip } from "./components/AttentionStrip";
import { Badge } from "./components/Badge";
import { BrandLogo } from "./components/BrandLogo";
import { CommandPalette } from "./components/CommandPalette";
import { SegmentedControl } from "./components/SegmentedControl";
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
  const [toast, setToast] = useState<{ id: number; msg: string; error?: boolean; visible: boolean } | null>(null);
  const [toastHovered, setToastHovered] = useState(false);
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
  const [pendingTickets, setPendingTickets] = useState<InboxTicket[]>([]);
  const [selectedTicketId, setSelectedTicketId] = useState<string | null>(null);
  const [pendingInboxCount, setPendingInboxCount] = useState(0);
  const [staleSources, setStaleSources] = useState<{ core: string | null; threads: string | null; inbox: string | null }>({
    core: null,
    threads: null,
    inbox: null,
  });
  const [nowMs, setNowMs] = useState(() => Date.now());

  const [jobs, setJobs] = useState<SnapshotJob[]>([]);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [tunnel, setTunnel] = useState<TunnelStatus | null>(null);

  const t = useMemo(() => createTranslator(locale), [locale]);

  const notify = useCallback((msg: string, error = false) => {
    setToast({ id: Date.now(), msg, error, visible: true });
  }, []);

  const dismissToast = useCallback(() => {
    setToast((prev) => (prev ? { ...prev, visible: false } : null));
  }, []);

  // Sonner-grade toast lifecycle: pause on hover, smooth CSS exit before unmount
  useEffect(() => {
    if (!toast) return;
    if (!toast.visible) {
      const cleanup = window.setTimeout(() => setToast(null), 260);
      return () => window.clearTimeout(cleanup);
    }
    if (toastHovered) return;
    const timer = window.setTimeout(() => {
      setToast((prev) => (prev && prev.id === toast.id ? { ...prev, visible: false } : prev));
    }, 3200);
    return () => window.clearTimeout(timer);
  }, [toast, toastHovered]);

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
    let hadDisconnect = false;

    const connect = () => {
      if (disposed) return;
      source = new EventSource("/api/events");
      source.onopen = () => {
        setSseConnected(true);
        if (hadDisconnect) {
          hadDisconnect = false;
          // Refresh ephemeral token silently if local server restarted
          void bootstrapSession(true).then(() => setRevision((r) => r + 1)).catch(() => undefined);
        }
      };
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
        hadDisconnect = true;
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

  // Load snapshot & tunnel status (keep last-good data on transient errors)
  const loadCore = useCallback(async () => {
    if (!ready) return;
    const [snapRes, tunRes] = await Promise.allSettled([api.snapshot(), api.tunnel()]);
    if (snapRes.status === "fulfilled") {
      const snap = snapRes.value;
      setJobs(snap.jobs);
      setPendingTickets(snap.inbox);
      setPendingInboxCount(snap.inbox.length);
      setStaleSources((prev) => (prev.core ? { ...prev, core: null } : prev));
      setSelectedJobId((prev) =>
        prev && snap.jobs.some((j) => j.job_id === prev) ? prev : (snap.jobs[0]?.job_id ?? null),
      );
    } else {
      const msg = snapRes.reason instanceof Error ? snapRes.reason.message : String(snapRes.reason);
      setStaleSources((prev) => ({ ...prev, core: msg }));
      notify(msg, true);
    }
    if (tunRes.status === "fulfilled") {
      setTunnel(tunRes.value);
    } else {
      const msg = tunRes.reason instanceof Error ? tunRes.reason.message : String(tunRes.reason);
      if (snapRes.status === "fulfilled") {
        notify(msg, true);
      }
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
      setStaleSources((prev) => (prev.threads ? { ...prev, threads: null } : prev));
      setSelectedThreadId((prev) =>
        prev && res.threads.some((th) => th.thread_id === prev) ? prev : (res.threads[0]?.thread_id ?? null),
      );
    } catch (err) {
      const msg = (err as Error).message;
      setStaleSources((prev) => ({ ...prev, threads: msg }));
      notify(msg, true);
    }
  }, [ready, threadQuery, threadCwd, threadState, includeArchived, notify]);

  const loadInbox = useCallback(async () => {
    if (!ready) return;
    try {
      const res = await api.inbox(inboxStatus);
      setInboxTickets(res.inbox);
      setStaleSources((prev) => (prev.inbox ? { ...prev, inbox: null } : prev));
    } catch (err) {
      const msg = (err as Error).message;
      setStaleSources((prev) => ({ ...prev, inbox: msg }));
      notify(msg, true);
    }
  }, [ready, inboxStatus, notify]);

  // Refresh clock every 30s only while an active job is running so stuck badges stay live
  const hasActiveJobs = useMemo(() => jobs.some((j) => isActiveJobState(j.state)), [jobs]);
  useEffect(() => {
    if (!hasActiveJobs) return;
    setNowMs(Date.now());
    const id = window.setInterval(() => setNowMs(Date.now()), 30_000);
    return () => window.clearInterval(id);
  }, [hasActiveJobs]);

  const knownJobIds = useMemo(() => new Set(jobs.map((j) => j.job_id)), [jobs]);
  const attention = useMemo(
    () => buildAttentionItems({ tickets: pendingTickets, jobs, threads, nowMs }),
    [pendingTickets, jobs, threads, nowMs],
  );
  const activeWorkers = useMemo(() => buildActiveWorkers({ jobs, threads, nowMs }), [jobs, threads, nowMs]);
  const staleReason = staleSources.core || staleSources.threads || staleSources.inbox;
  const isStale = Boolean(staleReason);

  const handleWorkerSelect = useCallback((worker: ActiveWorkerItem) => {
    setSelectedJobId(worker.jobId);
    setView("xray");
  }, []);

  const handleAttentionSelect = useCallback(
    (item: AttentionItem) => {
      if (item.target.view === "inbox") {
        if (inboxStatus !== "pending") {
          setInboxTickets(pendingTickets);
          setInboxStatus("pending");
        }
        setSelectedTicketId(item.target.ticketId);
        setView("inbox");
      } else if (item.target.view === "xray") {
        setSelectedJobId(item.target.jobId);
        setView("xray");
      } else {
        setSelectedThreadId(item.target.threadId);
        setView("threads");
      }
    },
    [inboxStatus, pendingTickets],
  );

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

  const localeOptions = useMemo(
    () => [
      { value: "zh" as const, label: "中文" },
      { value: "en" as const, label: "EN" },
    ],
    [],
  );

  const themeOptions = useMemo(
    () => [
      {
        value: "light" as const,
        label: <Sun className="h-3.5 w-3.5" />,
        ariaLabel: t("themeLight"),
        title: t("themeLight"),
      },
      {
        value: "system" as const,
        label: <Monitor className="h-3.5 w-3.5" />,
        ariaLabel: t("themeSystem"),
        title: t("themeSystem"),
      },
      {
        value: "dark" as const,
        label: <Moon className="h-3.5 w-3.5" />,
        ariaLabel: t("themeDark"),
        title: t("themeDark"),
      },
    ],
    [t],
  );

  return (
    <div
      className={`app-shell flex h-full w-full flex-col gap-3.5 overflow-hidden p-3 md:flex-row md:gap-4 md:p-5 ${isCompact ? "compact-root" : ""}`}
    >
      {/* Left Frosted Acrylic Dock */}
      <aside className="app-rail acrylic-rail scroller flex shrink-0 flex-col justify-between gap-5 overflow-y-auto rounded-2xl p-3.5 md:w-[264px]">
        <div className="app-rail-top space-y-5">
          {/* Official Brand header */}
          <div className="app-brand flex items-center justify-between gap-2.5 px-1.5 pt-1">
            <div className="flex min-w-0 items-center gap-3">
              <BrandLogo className="app-brand-logo h-10 w-10 rounded-[11px] shadow-sm" />
              <div className="app-brand-text min-w-0">
                <div className="flex items-center gap-1.5">
                  <span className="truncate text-[15px] font-semibold tracking-tight text-[var(--ink-primary)]">
                    relaypass
                  </span>
                  <span className="pill-accent shrink-0 rounded-md px-1.5 py-0.2 font-mono-code text-[10px] font-medium">
                    v2.4
                  </span>
                </div>
                <p className="hide-in-compact mt-0.5 truncate text-[11.5px] text-[var(--ink-muted)]" title={t("brandSub")}>
                  {t("brandSub")}
                </p>
              </div>
            </div>
          </div>

          {/* Primary Navigation */}
          <nav aria-label="Primary" className="app-nav grid grid-cols-5 gap-1.5 md:grid-cols-1 md:space-y-2">
            {navItems.map((item) => {
              const Icon = item.icon;
              const active = view === item.key;
              return (
                <button
                  key={item.key}
                  type="button"
                  data-active={active}
                  onClick={() => setView(item.key)}
                  title={item.label}
                  className={`row-interactive nav-dock-item flex min-h-[48px] min-w-0 items-center justify-center gap-3 rounded-[14px] px-3.5 py-2.5 text-[14px] md:justify-between md:pl-4 md:pr-3.5 ${
                    active
                      ? "font-semibold text-[var(--ink-primary)]"
                      : "font-normal text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
                  }`}
                >
                  <span className="nav-item-main flex min-w-0 items-center gap-3">
                    <Icon
                      strokeWidth={active ? 2.05 : 1.65}
                      className={`h-[19px] w-[19px] shrink-0 transition-colors duration-150 ${
                        active ? "text-[var(--accent)]" : "text-[var(--ink-muted)]"
                      }`}
                    />
                    <span className="nav-label hidden truncate leading-5 md:inline">{item.label}</span>
                  </span>
                  {item.count !== undefined && (
                    <span
                      className={`nav-count hidden shrink-0 rounded-full px-2 py-0.5 text-[11px] font-semibold tabular-nums md:inline ${
                        active ? "pill-accent" : "pill-neutral"
                      }`}
                    >
                      {t.num(item.count, 0)}
                    </span>
                  )}
                </button>
              );
            })}
          </nav>
        </div>

        {/* Tunnel & Authorized Roots Dock */}
        <div className="hide-in-compact hidden md:block">
          <div className="acrylic-inset space-y-3 rounded-2xl p-3.5">
            <div className="flex items-center justify-between gap-2">
              <span className="truncate text-xs font-semibold text-[var(--ink-secondary)]">
                {t("tunnelDockTitle")}
              </span>
              <Badge tone={tunnel?.ready ? "ok" : tunnel?.configured ? "warn" : "neutral"}>
                {tunnel?.ready
                  ? t("tunnelOnline")
                  : tunnel?.configured
                    ? t("tunnelConfigured")
                    : t("tunnelOffline")}
              </Badge>
            </div>
            {tunnel?.task && tunnel.task !== "unavailable" && (
              <div className="flex items-center justify-between gap-2 text-xs text-[var(--ink-muted)]">
                <span className="shrink-0">{t("tunnelTask")}</span>
                <span className="truncate font-mono-code text-[var(--ink-secondary)]" title={tunnel.task}>
                  {t.state(tunnel.task)}
                </span>
              </div>
            )}
            <div className="space-y-1.5">
              <div className="text-[11px] font-medium text-[var(--ink-muted)]">
                {t("tunnelRoots")} ({tunnel?.roots.length ?? 0})
              </div>
              {tunnel && tunnel.roots.length > 0 ? (
                <div className="space-y-1">
                  {tunnel.roots.slice(0, 5).map((r) => (
                    <button
                      key={r.path}
                      type="button"
                      title={r.path}
                      data-active={threadCwd === r.path}
                      onClick={() => {
                        setThreadCwd((prev) => (prev === r.path ? "" : r.path));
                        setView("threads");
                      }}
                      className="row-interactive flex w-full min-w-0 items-center gap-2 rounded-xl px-2.5 py-1.5 text-left text-xs text-[var(--ink-secondary)]"
                    >
                      <FolderGit2 className="h-3.5 w-3.5 shrink-0 text-[var(--accent)]" />
                      <span className="truncate font-mono-code">{r.name || r.path}</span>
                    </button>
                  ))}
                </div>
              ) : (
                <div className="text-xs text-[var(--ink-muted)]">{t("tunnelNoRoots")}</div>
              )}
            </div>
          </div>
        </div>
      </aside>

      {/* Main Content Column */}
      <div className="main-column flex min-h-0 min-w-0 flex-1 flex-col gap-3.5">
        {/* Top Detached Acrylic Bar */}
        <header className="app-header acrylic-pane flex shrink-0 flex-wrap items-center justify-between gap-2.5 rounded-2xl px-5 py-3">
          <div className="flex min-w-0 items-center gap-3">
            <h1 className="truncate text-[15px] font-semibold tracking-tight text-[var(--ink-primary)]">
              {navItems.find((n) => n.key === view)?.label}
            </h1>
            <Badge tone={sseConnected ? "ok" : "warn"}>
              {sseConnected ? <span className="live-dot" aria-hidden="true" /> : <Radio className="h-2.5 w-2.5" />}
              {sseConnected ? t("sseLive") : t("sseOffline")}
            </Badge>
            {isStale && (
              <Badge tone="warn" title={`${t("staleHint")} (${staleReason})`}>
                {t("staleBadge")}
              </Badge>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {/* Command Palette trigger */}
            <button
              type="button"
              onClick={() => setPaletteOpen(true)}
              className="btn-acrylic inline-flex items-center gap-2 rounded-xl px-3 py-1.5 text-xs text-[var(--ink-secondary)]"
            >
              <Search className="h-3.5 w-3.5 shrink-0" />
              <span className="hidden sm:inline">{t("cmdTrigger")}</span>
              <kbd className="hidden rounded bg-[var(--acrylic-inset)] px-1.5 py-0.5 font-mono-code text-[10px] text-[var(--ink-muted)] sm:inline-block">
                Ctrl K
              </kbd>
            </button>

            {/* iOS Sliding Locale Switcher */}
            <SegmentedControl
              options={localeOptions}
              value={locale}
              onChange={setLocale}
              ariaLabel={t("localeSwitchLabel")}
              size="xs"
            />

            {/* iOS 3-Stop Sliding Theme Switcher */}
            <SegmentedControl
              options={themeOptions}
              value={theme}
              onChange={setTheme}
              ariaLabel={t("themeSwitchLabel")}
              size="xs"
            />

            <button
              type="button"
              onClick={refreshAll}
              aria-label={t("refresh")}
              title={t("refresh")}
              className="btn-acrylic inline-flex h-8 w-8 items-center justify-center rounded-xl text-[var(--ink-secondary)]"
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${refreshSpin ? "spin-once" : ""}`}
                onAnimationEnd={() => setRefreshSpin(false)}
              />
            </button>
          </div>
        </header>

        <AttentionStrip items={attention.items} total={attention.total} onSelect={handleAttentionSelect} t={t} />
        <ActiveWorkersStrip workers={activeWorkers} onSelect={handleWorkerSelect} t={t} />

        {/* Active View Surface */}
        <main className="min-h-0 flex-1">
          <div key={view} className="view-enter h-full min-h-0">
            {view === "threads" && (
              <ThreadsView
                threads={threads}
                repos={repos}
                jobs={jobs}
                nowMs={nowMs}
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
                selectedTicketId={selectedTicketId}
                onSelectTicket={setSelectedTicketId}
                knownJobIds={knownJobIds}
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
                nowMs={nowMs}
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

      {/* Sonner-grade Interruptible Toast */}
      {toast && (
        <div
          role="status"
          data-visible={toast.visible}
          onMouseEnter={() => setToastHovered(true)}
          onMouseLeave={() => setToastHovered(false)}
          className={`acrylic-strong rp-toast fixed bottom-4 right-4 z-50 flex max-w-sm items-center gap-2.5 rounded-2xl px-3.5 py-2.5 text-xs font-medium ${
            toast.error ? "rp-toast-err" : "rp-toast-ok"
          }`}
        >
          {toast.error ? (
            <AlertCircle className="h-4 w-4 shrink-0 text-[var(--err-ink)]" aria-hidden="true" />
          ) : (
            <CheckCircle2 className="h-4 w-4 shrink-0 text-[var(--accent)]" aria-hidden="true" />
          )}
          <span className="wrap-anywhere min-w-0 flex-1">{toast.msg}</span>
          <button
            type="button"
            onClick={dismissToast}
            aria-label={t("close")}
            className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-md text-[var(--ink-muted)] hover:bg-[var(--acrylic-hover)] hover:text-[var(--ink-primary)]"
          >
            <X className="h-3 w-3" />
          </button>
        </div>
      )}
    </div>
  );
}
