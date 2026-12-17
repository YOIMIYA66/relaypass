import { clsx } from "clsx";
import { Check, ChevronDown } from "lucide-react";
import { useEffect, useId, useRef, useState } from "react";
import type { Tone } from "./Badge";

export interface SelectOption {
  value: string;
  label: string;
  subLabel?: string;
  tone?: Tone;
}

const DOT_CLASS: Record<Tone, string> = {
  accent: "bg-[var(--accent)]",
  ok: "bg-[#10b981]",
  warn: "bg-[#f59e0b]",
  err: "bg-[#ef4444]",
  neutral: "bg-[var(--ink-muted)]",
};

export function AcrylicSelect({
  options,
  value,
  onChange,
  ariaLabel,
  placeholder,
  className,
  align = "left",
}: {
  options: ReadonlyArray<SelectOption>;
  value: string;
  onChange: (next: string) => void;
  ariaLabel: string;
  placeholder?: string;
  className?: string;
  align?: "left" | "right";
}) {
  const [open, setOpen] = useState(false);
  const [placement, setPlacement] = useState<"bottom" | "top">("bottom");
  const [highlightIdx, setHighlightIdx] = useState(0);
  const rootRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const listboxId = useId();

  const selectedIndex = options.findIndex((o) => o.value === value);
  const selectedOption = selectedIndex >= 0 ? options[selectedIndex] : null;

  useEffect(() => {
    if (!open) return;
    setHighlightIdx(selectedIndex >= 0 ? selectedIndex : 0);
    const rect = rootRef.current?.getBoundingClientRect();
    if (rect) {
      const spaceBelow = window.innerHeight - rect.bottom;
      setPlacement(spaceBelow < 240 && rect.top > 240 ? "top" : "bottom");
    }
  }, [open, selectedIndex]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (ev: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(ev.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.stopPropagation();
        setOpen(false);
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown, true);
    };
  }, [open]);

  useEffect(() => {
    if (!open) return;
    const el = listRef.current?.querySelector<HTMLElement>(`[data-opt-index="${highlightIdx}"]`);
    el?.scrollIntoView({ block: "nearest" });
  }, [open, highlightIdx]);

  const handleTriggerKeyDown = (ev: React.KeyboardEvent<HTMLButtonElement>) => {
    if (!open) {
      if (ev.key === "ArrowDown" || ev.key === "ArrowUp" || ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        setOpen(true);
      }
      return;
    }
    if (ev.key === "ArrowDown") {
      ev.preventDefault();
      setHighlightIdx((i) => (i + 1) % Math.max(1, options.length));
    } else if (ev.key === "ArrowUp") {
      ev.preventDefault();
      setHighlightIdx((i) => (i - 1 + options.length) % Math.max(1, options.length));
    } else if (ev.key === "Home") {
      ev.preventDefault();
      setHighlightIdx(0);
    } else if (ev.key === "End") {
      ev.preventDefault();
      setHighlightIdx(Math.max(0, options.length - 1));
    } else if (ev.key === "Enter" || ev.key === " ") {
      ev.preventDefault();
      const chosen = options[highlightIdx];
      if (chosen) {
        onChange(chosen.value);
      }
      setOpen(false);
    } else if (ev.key === "Tab") {
      setOpen(false);
    }
  };

  const displayLabel = selectedOption?.label || placeholder || "";

  return (
    <div ref={rootRef} className={clsx("relative min-w-0", className)}>
      <button
        type="button"
        role="combobox"
        aria-label={ariaLabel}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={listboxId}
        title={displayLabel}
        data-open={open}
        onClick={() => setOpen((prev) => !prev)}
        onKeyDown={handleTriggerKeyDown}
        className="rp-select-trigger input-acrylic flex w-full min-w-0 items-center justify-between gap-2 rounded-xl px-2.5 py-1.5 text-left text-xs font-medium"
      >
        <span className="flex min-w-0 items-center gap-1.5">
          {selectedOption?.tone && (
            <span className={clsx("h-1.5 w-1.5 shrink-0 rounded-full", DOT_CLASS[selectedOption.tone])} />
          )}
          <span className="truncate">{displayLabel}</span>
        </span>
        <ChevronDown
          aria-hidden="true"
          className={clsx(
            "rp-select-chevron h-3.5 w-3.5 shrink-0 text-[var(--ink-muted)]",
            open && "rotate-180 text-[var(--accent)]",
          )}
        />
      </button>

      <div
        id={listboxId}
        ref={listRef}
        role="listbox"
        aria-label={ariaLabel}
        data-open={open}
        data-placement={placement}
        className={clsx(
          "rp-select-menu acrylic-strong scroller absolute z-40 max-h-72 min-w-full overflow-y-auto rounded-2xl p-1.5",
          placement === "bottom" ? "top-full mt-1.5" : "bottom-full mb-1.5",
          align === "right" ? "right-0" : "left-0",
        )}
      >
        {options.map((opt, idx) => {
          const isSelected = opt.value === value;
          const isHighlighted = idx === highlightIdx;
          return (
            <button
              key={opt.value}
              type="button"
              role="option"
              aria-selected={isSelected}
              data-opt-index={idx}
              data-active={isSelected}
              data-highlighted={isHighlighted}
              title={opt.subLabel ? `${opt.label} (${opt.subLabel})` : opt.label}
              onMouseEnter={() => setHighlightIdx(idx)}
              onClick={() => {
                onChange(opt.value);
                setOpen(false);
              }}
              className="rp-select-option flex w-full items-center justify-between gap-2.5 rounded-xl px-2.5 py-1.5 text-left text-xs"
            >
              <span className="flex min-w-0 items-center gap-2">
                {opt.tone && <span className={clsx("h-1.5 w-1.5 shrink-0 rounded-full", DOT_CLASS[opt.tone])} />}
                <span className={clsx("truncate", isSelected ? "font-semibold text-[var(--ink-primary)]" : "text-[var(--ink-primary)]")}>
                  {opt.label}
                </span>
              </span>
              <span className="flex shrink-0 items-center gap-1.5">
                {opt.subLabel && (
                  <span className="font-mono-code text-[10px] text-[var(--ink-muted)]">{opt.subLabel}</span>
                )}
                {isSelected && <Check aria-hidden="true" className="h-3.5 w-3.5 text-[var(--accent)]" />}
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}
