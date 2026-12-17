import { useEffect, useRef, type ReactNode } from "react";
import { X } from "lucide-react";

export function ModalDialog({
  open,
  onClose,
  title,
  closeLabel,
  children,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  closeLabel: string;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (open && !el.open) {
      el.showModal();
    } else if (!open && el.open) {
      el.close();
    }
  }, [open]);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const handleClose = () => onClose();
    el.addEventListener("close", handleClose);

    // Fallback for browsers without native <dialog closedby="any"> support
    const needsFallback = !("closedBy" in HTMLDialogElement.prototype);
    const handleClick = (event: MouseEvent) => {
      if (event.target !== el) return;
      const rect = el.getBoundingClientRect();
      const inside =
        rect.top <= event.clientY &&
        event.clientY <= rect.top + rect.height &&
        rect.left <= event.clientX &&
        event.clientX <= rect.left + rect.width;
      if (!inside) {
        el.close();
      }
    };
    if (needsFallback) {
      el.addEventListener("click", handleClick);
    }
    return () => {
      el.removeEventListener("close", handleClose);
      if (needsFallback) {
        el.removeEventListener("click", handleClick);
      }
    };
  }, [onClose]);

  return (
    <dialog
      ref={ref}
      {...({ closedby: "any" } as Record<string, string>)}
      aria-label={title}
      className="acrylic-dialog"
    >
      <div className="acrylic-strong rounded-2xl overflow-hidden">
        <div className="flex items-center justify-between gap-3 border-b border-[var(--border-subtle)] px-4 py-3">
          <h2 className="text-sm font-semibold tracking-tight text-[var(--ink-primary)]">{title}</h2>
          <button
            type="button"
            onClick={() => ref.current?.close()}
            aria-label={closeLabel}
            className="btn-acrylic inline-flex h-7 w-7 items-center justify-center rounded-lg text-[var(--ink-secondary)]"
          >
            <X className="h-3.5 w-3.5" />
          </button>
        </div>
        <div className="p-4">{children}</div>
      </div>
    </dialog>
  );
}
