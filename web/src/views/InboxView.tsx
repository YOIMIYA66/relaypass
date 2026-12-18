import { useEffect, useId, useMemo, useState } from "react";
import { Check, CheckCircle2, ExternalLink, Inbox as InboxIcon, Scale, ShieldCheck, X } from "lucide-react";
import { api } from "../api";
import { Badge, stateTone } from "../components/Badge";
import { DiffViewer } from "../components/DiffViewer";
import { EvidenceBadge } from "../components/EvidenceBadge";
import { SegmentedControl } from "../components/SegmentedControl";
import { checkDecisionEvidence } from "../evidence";
import { shortTime, type Translator } from "../i18n";
import type { InboxTicket } from "../types";

export function InboxView({
  statusFilter,
  onStatusFilterChange,
  tickets,
  selectedTicketId,
  onSelectTicket,
  knownJobIds,
  onJumpThread,
  onJumpJob,
  onRefresh,
  onNotify,
  t,
}: {
  statusFilter: "pending" | "resolved" | "all";
  onStatusFilterChange: (s: "pending" | "resolved" | "all") => void;
  tickets: InboxTicket[];
  selectedTicketId?: string | null;
  onSelectTicket?: (id: string | null) => void;
  knownJobIds?: ReadonlySet<string>;
  onJumpThread: (threadId: string) => void;
  onJumpJob: (jobId: string) => void;
  onRefresh: () => void;
  onNotify: (msg: string, isError?: boolean) => void;
  t: Translator;
}) {
  const [internalSelectedId, setInternalSelectedId] = useState<string | null>(null);
  const selectedId = selectedTicketId !== undefined ? selectedTicketId : internalSelectedId;
  const setSelectedId = onSelectTicket ?? setInternalSelectedId;
  const [note, setNote] = useState("");
  const [decisionText, setDecisionText] = useState("");
  const [rationale, setRationale] = useState("");
  const [preserveText, setPreserveText] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const formUid = useId();

  useEffect(() => {
    if (!selectedId || !tickets.some((item) => item.id === selectedId)) {
      setSelectedId(tickets[0]?.id ?? null);
    }
  }, [tickets, selectedId, setSelectedId]);

  const selected = tickets.find((item) => item.id === selectedId) ?? null;

  useEffect(() => {
    setNote("");
    setDecisionText("");
    setRationale("");
    setPreserveText("");
  }, [selected?.id]);

  const statusOptions = useMemo(
    () => [
      { value: "pending" as const, label: t("inboxPending") },
      { value: "resolved" as const, label: t("inboxResolved") },
      { value: "all" as const, label: t("inboxAll") },
    ],
    [t],
  );

  const handleApprove = async (approve: boolean) => {
    if (!selected) return;
    setSubmitting(true);
    try {
      if (approve) {
        await api.approveTicket(selected.id, note);
      } else {
        await api.rejectTicket(selected.id, note);
      }
      onNotify(t("actionSuccess"));
      onRefresh();
    } catch (err) {
      onNotify((err as Error).message, true);
    } finally {
      setSubmitting(false);
    }
  };

  const handleResolve = async () => {
    if (!selected || !decisionText.trim()) return;
    setSubmitting(true);
    try {
      const pins = preserveText
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean);
      await api.resolveDecision(selected.id, decisionText.trim(), rationale.trim(), pins);
      onNotify(t("actionSuccess"));
      onRefresh();
    } catch (err) {
      onNotify((err as Error).message, true);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="grid h-full min-h-0 grid-cols-1 gap-4 lg:grid-cols-[364px_minmax(0,1fr)]">
      {/* Left: Sliding Filter + Tickets */}
      <section className="acrylic-pane flex min-h-0 flex-col rounded-2xl p-3.5">
        <SegmentedControl
          options={statusOptions}
          value={statusFilter}
          onChange={onStatusFilterChange}
          fullWidth
          size="sm"
        />

        <div className="scroller mt-3.5 flex-1 space-y-2 overflow-y-auto pr-1">
          {tickets.length === 0 ? (
            <div className="flex flex-col items-center justify-center px-4 py-12 text-center">
              <InboxIcon className="mb-2 h-6 w-6 text-[var(--ink-muted)] opacity-60" />
              <div className="text-xs text-[var(--ink-muted)]">{t("noInbox")}</div>
            </div>
          ) : (
            tickets.map((ticket) => (
              <button
                key={ticket.id}
                type="button"
                data-active={ticket.id === selected?.id}
                onClick={() => setSelectedId(ticket.id)}
                className="row-interactive w-full rounded-xl p-3 text-left"
              >
                <div className="flex items-center justify-between gap-2">
                  <Badge tone={ticket.kind === "decision" ? "accent" : "warn"}>
                    {ticket.kind === "decision" ? (
                      <Scale className="h-2.5 w-2.5" />
                    ) : (
                      <ShieldCheck className="h-2.5 w-2.5" />
                    )}
                    {ticket.kind === "decision" ? t("decisionKind") : t("approvalKind")}
                  </Badge>
                  <div className="flex items-center gap-1">
                    {ticket.kind === "decision" && (
                      <EvidenceBadge
                        check={checkDecisionEvidence(ticket, { knownJobIds })}
                        t={t}
                        className="px-1.5 py-0 text-[10px]"
                      />
                    )}
                    <Badge tone={stateTone(ticket.status)} title={ticket.status}>
                      {t.state(ticket.status)}
                    </Badge>
                  </div>
                </div>
                <div className="mt-2 line-clamp-2 text-[13.5px] font-medium leading-snug text-[var(--ink-primary)]" title={ticket.title}>
                  {ticket.title}
                </div>
                <div className="mt-1.5 flex items-center justify-between gap-2 text-[11px] text-[var(--ink-muted)] tabular-nums">
                  <span className="truncate">{ticket.requested_by}</span>
                  <span className="shrink-0">{shortTime(ticket.resolved_at || ticket.decided_at || ticket.created_at)}</span>
                </div>
              </button>
            ))
          )}
        </div>
      </section>

      {/* Right: Ticket Detail & Actions */}
      <section className="acrylic-pane flex min-h-0 flex-col rounded-2xl p-5">
        {!selected ? (
          <div className="flex flex-1 flex-col items-center justify-center text-center text-sm text-[var(--ink-muted)]">
            <CheckCircle2 className="mb-2 h-8 w-8 opacity-40" />
            <p>{t("selectTicket")}</p>
          </div>
        ) : (
          <div key={selected.id} className="panel-enter scroller flex-1 space-y-5 overflow-y-auto pr-1">
            <div className="border-b border-[var(--border-subtle)] pb-3">
              <div className="flex flex-wrap items-center gap-2">
                <Badge tone={selected.kind === "decision" ? "accent" : "warn"}>
                  {selected.kind === "decision" ? t("decisionKind") : t("approvalKind")}
                </Badge>
                <Badge tone={stateTone(selected.status)} title={selected.status}>
                  {t.state(selected.status)}
                </Badge>
                {selected.action && (
                  <Badge tone="neutral" title={selected.action}>
                    {t.tag(selected.action)}
                  </Badge>
                )}
                {selected.kind === "decision" && (
                  <EvidenceBadge check={checkDecisionEvidence(selected, { knownJobIds })} t={t} />
                )}
              </div>
              <h2 className="wrap-anywhere mt-2 text-[17px] font-semibold text-[var(--ink-primary)]">{selected.title}</h2>
              <div className="mt-1.5 flex flex-wrap items-center gap-2 font-mono-code text-[11px] text-[var(--ink-muted)]">
                <span className="wrap-anywhere">{selected.id}</span>
                <span>· {selected.requested_by}</span>
                <span>· {shortTime(selected.created_at)}</span>
                {selected.thread_id && (
                  <button
                    type="button"
                    onClick={() => onJumpThread(selected.thread_id!)}
                    className="pill-accent inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] hover:opacity-85"
                  >
                    <ExternalLink className="h-2.5 w-2.5 shrink-0" />
                    {selected.thread_id}
                  </button>
                )}
                {selected.job_id && (
                  <button
                    type="button"
                    onClick={() => onJumpJob(selected.job_id!)}
                    className="pill-accent inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] hover:opacity-85"
                  >
                    <ExternalLink className="h-2.5 w-2.5 shrink-0" />
                    {selected.job_id}
                  </button>
                )}
              </div>
            </div>

            {selected.context_packet && (
              <div className="space-y-1.5">
                <h3 className="text-xs font-semibold text-[var(--ink-secondary)]">{t("contextPacket")}</h3>
                <pre className="acrylic-inset wrap-anywhere rounded-xl p-3.5 font-sans text-[13.5px] leading-[1.7] text-[var(--ink-primary)] whitespace-pre-wrap">
                  {selected.context_packet}
                </pre>
              </div>
            )}

            {selected.diff_excerpt && (
              <div className="space-y-1.5">
                <h3 className="text-xs font-semibold text-[var(--ink-secondary)]">{t("diffExcerpt")}</h3>
                <DiffViewer rawText={selected.diff_excerpt} title={selected.id} t={t} />
              </div>
            )}

            {selected.status === "pending" ? (
              selected.kind === "approval" ? (
                <form
                  onSubmit={(ev) => {
                    ev.preventDefault();
                    void handleApprove(true);
                  }}
                  onKeyDown={(ev) => {
                    if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter" && !submitting) {
                      ev.preventDefault();
                      void handleApprove(true);
                    }
                  }}
                  className="acrylic-inset space-y-3 rounded-2xl p-4"
                >
                  <div className="space-y-1.5">
                    <label
                      htmlFor={`${formUid}-note`}
                      className="flex items-center justify-between text-xs font-medium text-[var(--ink-secondary)]"
                    >
                      <span>{t("fieldNoteLabel")}</span>
                      <span className="text-[10px] font-normal text-[var(--ink-muted)]">{t("optionalTag")}</span>
                    </label>
                    <textarea
                      id={`${formUid}-note`}
                      rows={3}
                      value={note}
                      onChange={(e) => setNote(e.target.value)}
                      placeholder={t("notePlaceholder")}
                      className="input-acrylic textarea-acrylic scroller w-full rounded-xl px-3 py-2 text-[13px]"
                    />
                  </div>
                  <div className="flex flex-wrap items-center gap-2 pt-0.5">
                    <button
                      type="submit"
                      disabled={submitting}
                      className="btn-primary inline-flex items-center gap-1.5 rounded-xl px-4 py-2 text-xs font-medium"
                    >
                      <Check className="h-3.5 w-3.5" />
                      <span>{t("approveBtn")}</span>
                      <kbd className="ml-0.5 hidden rounded bg-white/20 px-1 py-0.2 font-mono-code text-[10px] sm:inline">
                        Ctrl ↵
                      </kbd>
                    </button>
                    <button
                      type="button"
                      disabled={submitting}
                      onClick={() => handleApprove(false)}
                      className="btn-danger inline-flex items-center gap-1.5 rounded-xl px-4 py-2 text-xs font-medium"
                    >
                      <X className="h-3.5 w-3.5" />
                      {t("rejectBtn")}
                    </button>
                  </div>
                </form>
              ) : (
                <form
                  onSubmit={(ev) => {
                    ev.preventDefault();
                    void handleResolve();
                  }}
                  onKeyDown={(ev) => {
                    if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter" && !submitting && decisionText.trim()) {
                      ev.preventDefault();
                      void handleResolve();
                    }
                  }}
                  className="acrylic-inset space-y-3.5 rounded-2xl p-4"
                >
                  <div className="space-y-1.5">
                    <label
                      htmlFor={`${formUid}-decision`}
                      className="block text-xs font-medium text-[var(--ink-secondary)]"
                    >
                      {t("fieldDecisionLabel")}
                    </label>
                    {selected.options && selected.options.length > 0 && (
                      <div className="flex flex-wrap gap-1.5 pb-1">
                        {selected.options.map((opt) => {
                          const active = decisionText === opt;
                          return (
                            <button
                              key={opt}
                              type="button"
                              onClick={() => setDecisionText(opt)}
                              className={`inline-flex items-center gap-1 rounded-xl px-3 py-1.5 text-xs font-medium ${
                                active ? "pill-accent" : "btn-acrylic"
                              }`}
                            >
                              {active && <Check className="h-3 w-3 shrink-0" />}
                              <span>{opt}</span>
                            </button>
                          );
                        })}
                      </div>
                    )}
                    <input
                      id={`${formUid}-decision`}
                      type="text"
                      value={decisionText}
                      onChange={(e) => setDecisionText(e.target.value)}
                      placeholder={t("decisionPlaceholder")}
                      className="input-acrylic w-full rounded-xl px-3 py-2 text-[13px]"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <label
                      htmlFor={`${formUid}-rationale`}
                      className="flex items-center justify-between text-xs font-medium text-[var(--ink-secondary)]"
                    >
                      <span>{t("fieldRationaleLabel")}</span>
                      <span className="text-[10px] font-normal text-[var(--ink-muted)]">{t("optionalTag")}</span>
                    </label>
                    <textarea
                      id={`${formUid}-rationale`}
                      rows={2}
                      value={rationale}
                      onChange={(e) => setRationale(e.target.value)}
                      placeholder={t("rationalePlaceholder")}
                      className="input-acrylic textarea-acrylic textarea-acrylic-sm scroller w-full rounded-xl px-3 py-2 text-[13px]"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <label
                      htmlFor={`${formUid}-preserve`}
                      className="flex items-center justify-between text-xs font-medium text-[var(--ink-secondary)]"
                    >
                      <span>{t("fieldPreserveLabel")}</span>
                      <span className="text-[10px] font-normal text-[var(--ink-muted)]">{t("optionalTag")}</span>
                    </label>
                    <textarea
                      id={`${formUid}-preserve`}
                      rows={2}
                      value={preserveText}
                      onChange={(e) => setPreserveText(e.target.value)}
                      placeholder={t("preservePlaceholder")}
                      className="input-acrylic textarea-acrylic textarea-acrylic-sm scroller w-full rounded-xl px-3 py-2 font-mono-code text-[13px]"
                    />
                  </div>
                  <div className="pt-0.5">
                    <button
                      type="submit"
                      disabled={submitting || !decisionText.trim()}
                      className="btn-primary inline-flex items-center gap-1.5 rounded-xl px-4 py-2 text-xs font-medium"
                    >
                      <Check className="h-3.5 w-3.5" />
                      <span>{t("resolveBtn")}</span>
                      <kbd className="ml-0.5 hidden rounded bg-white/20 px-1 py-0.2 font-mono-code text-[10px] sm:inline">
                        Ctrl ↵
                      </kbd>
                    </button>
                  </div>
                </form>
              )
            ) : (
              <div className="acrylic-inset space-y-2 rounded-2xl p-4 text-[13px]">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold text-[var(--ink-primary)]">
                    {t("decidedBy")}: {selected.decided_by || "—"}
                  </span>
                  <span className="text-[var(--ink-muted)] tabular-nums">
                    {shortTime(selected.resolved_at || selected.decided_at)}
                  </span>
                </div>
                {(selected.decision || selected.decision_note) && (
                  <div className="wrap-anywhere text-[var(--ink-primary)]">
                    <strong>{t("decisionResult")}:</strong> {selected.decision || selected.decision_note}
                  </div>
                )}
                {selected.rationale && (
                  <div className="wrap-anywhere text-[var(--ink-secondary)]">{selected.rationale}</div>
                )}
              </div>
            )}
          </div>
        )}
      </section>
    </div>
  );
}
