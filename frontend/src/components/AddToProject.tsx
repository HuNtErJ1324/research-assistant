import { useEffect, useId, useLayoutEffect, useRef, useState, type CSSProperties, type KeyboardEvent } from "react";
import { Link } from "react-router-dom";
import { useAddToProject, useProjects } from "../api/queries";
import type { ProjectRole, ProjectStatus } from "../api/types";
import { PROJECT_STATUS_LABEL } from "../lib/format";
import { Icon, Spinner } from "./Icon";
import { Segmented } from "./ui";

const ROLE_OPTIONS: { value: ProjectRole; label: string; title: string }[] = [
  { value: "cite", label: "Citation", title: "Goes into the project's bibliography" },
  { value: "related", label: "Related", title: "Relevant reading, not cited" },
];

/**
 * "Add to project" button + popover: pick the role (citation / related), then a project. Used on
 * brief cards, in the paper drawer and in the library bulk bar. Esc / outside click closes it.
 */
export function AddToProjectMenu({
  paperIds,
  exclude = [],
  statuses = ["active", "paused"],
  variant = "button",
  label = "Add to project",
  disabled,
  onAdded,
}: {
  paperIds: string[];
  exclude?: number[]; // projects the paper is already in (shown as "added")
  statuses?: ProjectStatus[];
  variant?: "icon" | "button";
  label?: string;
  disabled?: boolean;
  onAdded?: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [role, setRole] = useState<ProjectRole>("cite");
  const [pendingId, setPendingId] = useState<number | null>(null);
  const [pos, setPos] = useState<CSSProperties>({});
  const wrap = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const panelId = useId();
  const projects = useProjects();
  const add = useAddToProject();

  const offered = (projects.data ?? []).filter((p) => statuses.includes(p.status));
  const excluded = new Set(exclude);

  const close = (refocus: boolean) => {
    setOpen(false);
    if (refocus) trigger.current?.focus();
  };

  // Close on a pointer press outside.
  useEffect(() => {
    if (!open) return;
    const onDown = (e: PointerEvent) => {
      if (wrap.current && !wrap.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", onDown);
    return () => document.removeEventListener("pointerdown", onDown);
  }, [open]);

  // Keep the panel inside the viewport: align with the trigger's right or left edge, open upwards
  // when there isn't room below (e.g. the bulk bar pinned to the bottom on phones).
  useLayoutEffect(() => {
    if (!open || !trigger.current) return;
    const r = trigger.current.getBoundingClientRect();
    const vw = document.documentElement.clientWidth;
    const width = Math.min(300, vw - 16);
    const style: CSSProperties = { width };
    if (r.right - width >= 8) style.right = 0;
    else if (r.left + width <= vw - 8) style.left = 0;
    else style.left = 8 - r.left;
    const below = window.innerHeight - r.bottom;
    if (below < 320 && r.top > below) style.bottom = "calc(100% + 4px)";
    else style.top = "calc(100% + 4px)";
    setPos(style);
  }, [open]);

  // Move focus into the panel once it has content.
  const loaded = projects.isSuccess;
  useEffect(() => {
    if (!open) return;
    const first = panel.current?.querySelector<HTMLElement>(".menu-item:not([disabled])");
    (first ?? panel.current)?.focus();
  }, [open, loaded]);

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (!open) return;
    if (e.key === "Escape") {
      e.stopPropagation(); // don't close the paper drawer behind us
      e.preventDefault();
      close(true);
      return;
    }
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      const items = Array.from(panel.current?.querySelectorAll<HTMLElement>(".menu-item:not([disabled])") ?? []);
      if (!items.length) return;
      e.preventDefault();
      const idx = items.indexOf(document.activeElement as HTMLElement);
      const next = e.key === "ArrowDown" ? (idx + 1) % items.length : (idx <= 0 ? items.length : idx) - 1;
      items[next].focus();
    }
  };

  const choose = (projectId: number) => {
    setPendingId(projectId);
    add.mutate(
      { projectId, paperIds, role },
      {
        onSuccess: () => {
          close(true);
          onAdded?.();
        },
        onSettled: () => setPendingId(null),
      },
    );
  };

  const what = paperIds.length === 1 ? "this paper" : `${paperIds.length} papers`;

  return (
    <div
      ref={wrap}
      className="menu-wrap"
      onKeyDown={onKeyDown}
      onBlur={(e) => {
        if (open && !wrap.current?.contains(e.relatedTarget as Node | null) && e.relatedTarget) setOpen(false);
      }}
    >
      <button
        ref={trigger}
        type="button"
        className={variant === "icon" ? `icon-btn${open ? " is-on" : ""}` : `btn btn-sm${open ? " is-on" : ""}`}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-controls={open ? panelId : undefined}
        aria-label={variant === "icon" ? label : undefined}
        title={variant === "icon" ? label : undefined}
        disabled={disabled || paperIds.length === 0}
        onClick={() => setOpen((v) => !v)}
      >
        <Icon name="folderPlus" />
        {variant === "button" && <span>{label}</span>}
      </button>
      {open && (
        <div ref={panel} id={panelId} className="menu-pop" role="dialog" aria-label={`Add ${what} to a project`} tabIndex={-1} style={pos}>
          <div className="menu-head">
            <span className="control-label">Add {what} as</span>
            <Segmented label="Role" size="sm" value={role} options={ROLE_OPTIONS} onChange={setRole} />
          </div>
          {projects.isLoading ? (
            <p className="menu-note">
              <Spinner size={12} /> Loading projects…
            </p>
          ) : projects.isError ? (
            <p className="menu-note error-text">
              Couldn't load projects: {projects.error.message}{" "}
              <button type="button" className="link-btn" onClick={() => projects.refetch()}>
                Retry
              </button>
            </p>
          ) : offered.length === 0 ? (
            <p className="menu-note muted">No {statuses.length === 1 ? statuses[0] : "open"} projects yet.</p>
          ) : (
            <ul className="menu-list" aria-label="Projects">
              {offered.map((p) => {
                const already = excluded.has(p.id);
                return (
                  <li key={p.id}>
                    <button
                      type="button"
                      className="menu-item"
                      disabled={already || add.isPending}
                      onClick={() => choose(p.id)}
                    >
                      <span className="menu-item-name">{p.name}</span>
                      <span className="menu-item-meta">
                        {pendingId === p.id ? (
                          <Spinner size={12} label="Adding" />
                        ) : already ? (
                          "added"
                        ) : (
                          <>
                            {p.status !== "active" && `${PROJECT_STATUS_LABEL[p.status].toLowerCase()} · `}
                            {p.paper_count}
                          </>
                        )}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
          <div className="menu-foot">
            <Link to="/projects?new=1" className="menu-link" onClick={() => setOpen(false)}>
              <Icon name="plus" size={14} /> New project
            </Link>
          </div>
        </div>
      )}
    </div>
  );
}
