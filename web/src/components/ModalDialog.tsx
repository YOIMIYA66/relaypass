import { useCallback, useEffect, useRef, type ReactNode } from "react";
import { X } from "lucide-react";

function supportsNativeTopLayerExit(): boolean {
  return Boolean(
    window.CSS?.supports?.("overlay", "auto") &&
      window.CSS?.supports?.("transition-behavior", "allow-discrete"),
  );
}

export function ModalDialog({
  open,
  onClose,
  title,
  closeLabel,
  instant = false,
  children,
}: {
  open: boolean;
  onClose: () => void;
  title: string;
  closeLabel: string;
  instant?: boolean;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);

  const closeAnimated = useCallback(async (el: HTMLDialogElement) => {
    if (!el.open) return;
    if (!supportsNativeTopLayerExit()) {
      if (el.hasAttribute("data-closing")) return;
      el.setAttribute("data-closing", "");
      const animations = el.getAnimations?.({ subtree: true }) ?? [];
      if (animations.length > 0) {
        await Promise.race([
          Promise.allSettled(animations.map((a) => a.finished)),
          new Promise((resolve) => window.setTimeout(resolve, 400)),
        ]);
      }
      if (!el.hasAttribute("data-closing")) return;
      el.removeAttribute("data-closing");
    }
    if (el.open) el.close();
  }, []);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (open && !el.open) {
      el.removeAttribute("data-closing");
      el.showModal();
    } else if (!open && el.open) {
      void closeAnimated(el);
    }
  }, [open, closeAnimated]);

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const handleClose = () => {
      el.removeAttribute("data-closing");
      onClose();
    };
    const handleCancel = (event: Event) => {
      if (!supportsNativeTopLayerExit()) {
        event.preventDefault();
        void closeAnimated(el);
      }
    };
    el.addEventListener("close", handleClose);
    el.addEventListener("cancel", handleCancel);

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
        void closeAnimated(el);
      }
    };
    if (needsFallback) {
      el.addEventListener("click", handleClick);
    }
    return () => {
      el.removeEventListener("close", handleClose);
      el.removeEventListener("cancel", handleCancel);
      if (needsFallback) {
        el.removeEventListener("click", handleClick);
      }
    };
  }, [onClose, closeAnimated]);

  return (
    <dialog
      ref={ref}
      {...({ closedby: "any" } as Record<string, string>)}
      data-instant={instant ? "true" : undefined}
      aria-label={title}
      className="acrylic-dialog"
    >
      <div className="acrylic-strong rounded-2xl overflow-hidden">
        <div className="flex items-center justify-between gap-3 border-b border-[var(--border-subtle)] px-4 py-3">
          <h2 className="text-sm font-semibold tracking-tight text-[var(--ink-primary)]">{title}</h2>
          <button
            type="button"
            onClick={() => {
              if (ref.current) void closeAnimated(ref.current);
            }}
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
