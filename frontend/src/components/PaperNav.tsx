import { createContext, useContext, useEffect, useRef, type KeyboardEvent, type MouseEvent, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { Icon } from "./Icon";

export interface PaperNav {
  /** Open a paper in the drawer over the current screen (optionally at a page of its full text). */
  openPaper: (id: string, page?: number | null) => void;
  closePaper: () => void;
  drawerOpen: boolean;
}

export const PaperNavContext = createContext<PaperNav>({
  openPaper: () => {},
  closePaper: () => {},
  drawerOpen: false,
});

export const usePaperNav = () => useContext(PaperNavContext);

/** "/paper/<id>", or "/paper/<id>?page=N#fulltext" to open its full-text reader at page N. */
export const paperPath = (id: string, page?: number | null) =>
  `/paper/${encodeURIComponent(id)}${page ? `?page=${page}#fulltext` : ""}`;

/** A real link to /paper/:id (cmd-click opens a tab) that opens the drawer on plain click. */
export function PaperLink({
  id,
  page,
  className,
  children,
}: {
  id: string;
  page?: number | null; // open the full-text reader at this page
  className?: string;
  children: ReactNode;
}) {
  const { openPaper } = usePaperNav();
  const onClick = (e: MouseEvent<HTMLAnchorElement>) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
    e.preventDefault();
    openPaper(id, page);
  };
  return (
    <Link to={paperPath(id, page)} className={className} onClick={onClick}>
      {children}
    </Link>
  );
}

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/** Modal side panel (full screen on phones). Esc closes; focus is trapped and restored. */
export function Drawer({ onClose, label, children }: { onClose: () => void; label: string; children: ReactNode }) {
  const panel = useRef<HTMLElement>(null);

  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    panel.current?.focus();
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      document.body.style.overflow = prevOverflow;
      if (previous && document.contains(previous)) previous.focus({ preventScroll: true });
    };
  }, []);

  const onKeyDown = (e: KeyboardEvent<HTMLElement>) => {
    if (e.key === "Escape") {
      e.stopPropagation();
      onClose();
      return;
    }
    if (e.key !== "Tab" || !panel.current) return;
    const items = Array.from(panel.current.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
      (el) => el.offsetParent !== null,
    );
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    if (e.shiftKey && (document.activeElement === first || document.activeElement === panel.current)) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  };

  return (
    <div className="drawer-root">
      <div className="drawer-backdrop" onClick={onClose} aria-hidden="true" />
      <aside
        ref={panel}
        className="drawer"
        role="dialog"
        aria-modal="true"
        aria-label={label}
        tabIndex={-1}
        onKeyDown={onKeyDown}
      >
        <div className="drawer-bar">
          <button type="button" className="icon-btn" onClick={onClose} aria-label="Close paper">
            <Icon name="x" size={20} />
          </button>
        </div>
        <div className="drawer-body">{children}</div>
      </aside>
    </div>
  );
}
