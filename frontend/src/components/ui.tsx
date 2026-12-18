/** Small presentational atoms shared by the pages. */
import { useState, type KeyboardEvent, type ReactNode } from "react";
import type { Job, PaperStatus } from "../api/types";
import { useElapsed } from "../lib/hooks";
import { PRIORITY_LABEL, STATUS_LABEL, STATUS_MENU } from "../lib/format";
import { Icon, Spinner } from "./Icon";

export function StatusPill({ status }: { status: PaperStatus }) {
  return <span className={`pill status-${status}`}>{STATUS_LABEL[status]}</span>;
}

/** A status <select> styled as a pill (native control: accessible, good on iOS). */
export function StatusSelect({
  value,
  onChange,
  label = "Status",
  disabled,
}: {
  value: PaperStatus;
  onChange: (s: PaperStatus) => void;
  label?: string;
  disabled?: boolean;
}) {
  return (
    <span className={`pill-select status-${value}`}>
      <select
        aria-label={label}
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value as PaperStatus)}
        onClick={(e) => e.stopPropagation()}
      >
        {STATUS_MENU.map((s) => (
          <option key={s} value={s}>
            {STATUS_LABEL[s]}
          </option>
        ))}
      </select>
      <Icon name="chevronDown" size={12} />
    </span>
  );
}

export function PriorityBadge({ priority }: { priority: number }) {
  if (!priority) return null;
  return (
    <span className={`priority p${priority}`} title={`Priority: ${PRIORITY_LABEL[priority]}`}>
      <span className="sr-only">Priority {PRIORITY_LABEL[priority]}</span>
      {"▮".repeat(priority)}
      <span className="priority-empty" aria-hidden="true">
        {"▮".repeat(3 - priority)}
      </span>
    </span>
  );
}

export function Switch({
  checked,
  onChange,
  label,
  description,
  disabled,
}: {
  checked: boolean;
  onChange: (v: boolean) => void;
  label: ReactNode;
  description?: ReactNode;
  disabled?: boolean;
}) {
  return (
    <label className={`switch-row${disabled ? " disabled" : ""}`}>
      <span className="switch-text">
        <span className="switch-label">{label}</span>
        {description && <span className="switch-desc">{description}</span>}
      </span>
      <input
        type="checkbox"
        role="switch"
        className="switch"
        checked={checked}
        disabled={disabled}
        onChange={(e) => onChange(e.target.checked)}
      />
    </label>
  );
}

export function Segmented<T extends string>({
  value,
  options,
  onChange,
  label,
  size,
}: {
  value: T;
  options: { value: T; label: ReactNode; title?: string }[];
  onChange: (v: T) => void;
  label: string;
  size?: "sm";
}) {
  const onKey = (e: KeyboardEvent<HTMLDivElement>) => {
    const idx = options.findIndex((o) => o.value === value);
    if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
      e.preventDefault();
      const next = options[(idx + (e.key === "ArrowRight" ? 1 : options.length - 1)) % options.length];
      onChange(next.value);
    }
  };
  return (
    <div className={`segmented${size ? ` seg-${size}` : ""}`} role="radiogroup" aria-label={label} onKeyDown={onKey}>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="radio"
          aria-checked={o.value === value}
          tabIndex={o.value === value ? 0 : -1}
          title={o.title}
          className={o.value === value ? "active" : ""}
          onClick={() => onChange(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  );
}

export function EmptyState({
  icon = "info",
  title,
  children,
}: {
  icon?: Parameters<typeof Icon>[0]["name"];
  title: ReactNode;
  children?: ReactNode;
}) {
  return (
    <div className="empty">
      <Icon name={icon} size={28} />
      <h3>{title}</h3>
      {children && <div className="empty-body">{children}</div>}
    </div>
  );
}

export function ErrorBox({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const msg = error instanceof Error ? error.message : String(error);
  return (
    <div className="callout callout-error" role="alert">
      <Icon name="alert" />
      <div className="callout-body">
        <span>{msg}</span>
        {onRetry && (
          <button type="button" className="btn btn-sm" onClick={onRetry}>
            Retry
          </button>
        )}
      </div>
    </div>
  );
}

export function SkeletonLines({ lines = 3 }: { lines?: number }) {
  return (
    <div className="skeleton-block" aria-hidden="true">
      {Array.from({ length: lines }, (_, i) => (
        <div key={i} className="skeleton-line" style={{ width: `${90 - ((i * 17) % 40)}%` }} />
      ))}
    </div>
  );
}

export function SkeletonCards({ count = 4 }: { count?: number }) {
  return (
    <div className="stack" aria-busy="true" aria-label="Loading">
      {Array.from({ length: count }, (_, i) => (
        <div key={i} className="card skeleton-card">
          <div className="skeleton-line skeleton-title" />
          <SkeletonLines lines={3} />
        </div>
      ))}
    </div>
  );
}

/** One-line live view of a background job: spinner, progress text, elapsed time. */
export function JobProgress({ job, label }: { job: Job | undefined; label?: string }) {
  const running = !job || job.status === "queued" || job.status === "running";
  const elapsed = useElapsed(running);
  const text = !job
    ? "Starting…"
    : job.status === "queued"
      ? "Queued…"
      : job.status === "failed"
        ? `Failed: ${job.error ?? "unknown error"}`
        : job.status === "succeeded"
          ? "Done"
          : (job.progress ?? "Working…");
  return (
    <div className={`job-progress${job?.status === "failed" ? " failed" : ""}`} role="status" aria-live="polite">
      {running ? <Spinner /> : <Icon name={job?.status === "failed" ? "alert" : "check"} />}
      <span className="job-progress-text">
        {label && <strong>{label}: </strong>}
        {text}
      </span>
      {running && elapsed > 1 && <span className="muted tabular">{elapsed}s</span>}
    </div>
  );
}

/** Editable list of short strings (tags, keywords, logins). Enter/comma adds, Backspace removes. */
export function ChipsInput({
  value,
  onChange,
  placeholder,
  label,
  suggestions,
  normalize = (s) => s.trim(),
}: {
  value: string[];
  onChange: (v: string[]) => void;
  placeholder?: string;
  label: string;
  suggestions?: string[];
  normalize?: (s: string) => string;
}) {
  const [draft, setDraft] = useState("");
  const listId = suggestions?.length ? `chips-${label.replace(/\W+/g, "-").toLowerCase()}` : undefined;

  const add = (raw: string) => {
    const items = raw
      .split(",")
      .map(normalize)
      .filter((s) => s && !value.includes(s));
    if (items.length) onChange([...value, ...items]);
    setDraft("");
  };

  return (
    <div className="chips-input">
      {value.map((v) => (
        <span key={v} className="chip chip-removable">
          {v}
          <button type="button" aria-label={`Remove ${v}`} onClick={() => onChange(value.filter((x) => x !== v))}>
            <Icon name="x" size={12} />
          </button>
        </span>
      ))}
      <input
        aria-label={label}
        value={draft}
        list={listId}
        placeholder={value.length ? "" : placeholder}
        onChange={(e) => {
          const v = e.target.value;
          if (v.endsWith(",")) add(v);
          else setDraft(v);
        }}
        onKeyDown={(e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            if (draft.trim()) add(draft);
          } else if (e.key === "Backspace" && !draft && value.length) {
            onChange(value.slice(0, -1));
          }
        }}
        onBlur={() => draft.trim() && add(draft)}
      />
      {listId && (
        <datalist id={listId}>
          {suggestions!.filter((s) => !value.includes(s)).slice(0, 200).map((s) => (
            <option key={s} value={s} />
          ))}
        </datalist>
      )}
    </div>
  );
}

export function Stars({
  value,
  onChange,
}: {
  value: number | null;
  onChange: (v: number) => void;
}) {
  const v = value ?? 0;
  return (
    <div className="stars" role="radiogroup" aria-label="Rating">
      {[1, 2, 3, 4, 5].map((n) => (
        <button
          key={n}
          type="button"
          role="radio"
          aria-checked={v === n}
          aria-label={`${n} star${n > 1 ? "s" : ""}${v === n ? " (click to clear)" : ""}`}
          className={n <= v ? "on" : ""}
          onClick={() => onChange(v === n ? 0 : n)}
        >
          <Icon name="star" filled={n <= v} size={18} />
        </button>
      ))}
    </div>
  );
}
