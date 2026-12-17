export function ToggleSwitch({
  checked,
  onChange,
  label,
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  label: string;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      onClick={() => onChange(!checked)}
      className="group flex w-full items-center justify-between gap-2 rounded-lg px-0.5 py-0.5 text-left text-[11px] text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
    >
      <span className="truncate font-medium">{label}</span>
      <span
        aria-hidden="true"
        data-checked={checked}
        className="rp-switch-track relative inline-flex h-[18px] w-[32px] shrink-0 items-center rounded-full p-[2px]"
      >
        <span className="rp-switch-knob block h-[14px] w-[14px] rounded-full bg-white shadow-sm" />
      </span>
    </button>
  );
}
