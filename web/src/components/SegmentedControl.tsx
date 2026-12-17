import { clsx } from "clsx";
import type { ReactNode } from "react";

export interface SegmentedOption<T extends string> {
  value: T;
  label: ReactNode;
  ariaLabel?: string;
  title?: string;
}

export function SegmentedControl<T extends string>({
  options,
  value,
  onChange,
  ariaLabel,
  size = "sm",
  fullWidth = false,
  className,
}: {
  options: ReadonlyArray<SegmentedOption<T>>;
  value: T;
  onChange: (next: T) => void;
  ariaLabel?: string;
  size?: "xs" | "sm";
  fullWidth?: boolean;
  className?: string;
}) {
  const count = options.length;
  const activeIndex = Math.max(
    0,
    options.findIndex((o) => o.value === value),
  );
  const colsCls =
    count === 2
      ? "rp-seg-cols-2"
      : count === 3
        ? "rp-seg-cols-3"
        : "rp-seg-cols-4";

  return (
    <div
      role="tablist"
      aria-label={ariaLabel}
      className={clsx(
        "rp-seg-track",
        colsCls,
        fullWidth ? "w-full" : "inline-grid",
        size === "xs" ? "text-[11px]" : "text-xs",
        className,
      )}
    >
      <span
        aria-hidden="true"
        data-index={activeIndex}
        data-count={count}
        className="rp-seg-thumb"
      />
      {options.map((opt) => {
        const active = opt.value === value;
        return (
          <button
            key={opt.value}
            type="button"
            role="tab"
            aria-selected={active}
            aria-label={opt.ariaLabel}
            title={opt.title}
            data-active={active}
            onClick={() => onChange(opt.value)}
            className={clsx(
              "rp-seg-btn relative z-10 inline-flex min-w-0 items-center justify-center gap-1 whitespace-nowrap rounded-[9px] font-medium select-none",
              size === "xs" ? "px-2.5 py-1" : "px-3 py-1.5",
              active
                ? "text-[var(--ink-primary)]"
                : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]",
            )}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}
