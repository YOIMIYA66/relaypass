import { clsx } from "clsx";
import type { ReactNode } from "react";

export type Tone = "accent" | "ok" | "warn" | "err" | "neutral";

export function stateTone(state: string | null | undefined): Tone {
  const s = (state || "").toLowerCase();
  if (["pass", "passed", "approved", "completed", "accepted", "gate_passed", "verify_passed", "ready_for_final_review"].includes(s)) {
    return "ok";
  }
  if (["gate_failed", "verify_failed", "review_failed", "failed", "rejected", "blocked", "denied", "error"].includes(s)) {
    return "err";
  }
  if (["waiting_decision", "waiting_approval", "needs_revision", "needs_context", "changes_requested", "pending", "out-of-scope"].includes(s)) {
    return "warn";
  }
  if (["open", "planning", "running", "awaiting_review", "worker", "reviewer", "rereview", "external_review"].includes(s)) {
    return "accent";
  }
  return "neutral";
}

export function Badge({
  tone = "neutral",
  title,
  className,
  children,
}: {
  tone?: Tone;
  title?: string;
  className?: string;
  children: ReactNode;
}) {
  const cls =
    tone === "accent"
      ? "pill-accent"
      : tone === "ok"
        ? "pill-ok"
        : tone === "warn"
          ? "pill-warn"
          : tone === "err"
            ? "pill-err"
            : "pill-neutral";
  return (
    <span
      title={title}
      className={clsx(
        "inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium leading-4 tracking-[0.01em] whitespace-nowrap",
        cls,
        className,
      )}
    >
      {children}
    </span>
  );
}
