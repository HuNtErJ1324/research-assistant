import { useEffect, useState, type InputHTMLAttributes, type ReactNode } from "react";

type BaseInput = Omit<InputHTMLAttributes<HTMLInputElement>, "value" | "onChange" | "onBlur">;

/** Text input that commits on blur / Enter (not on every keystroke). */
export function CommitInput({
  value,
  onCommit,
  ...rest
}: BaseInput & { value: string; onCommit: (v: string) => void }) {
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  const commit = () => {
    if (draft !== value) onCommit(draft);
  };
  return (
    <input
      {...rest}
      value={draft}
      onChange={(e) => setDraft(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          commit();
        } else if (e.key === "Escape") setDraft(value);
      }}
    />
  );
}

/** Integer input clamped to [min, max]; invalid input reverts. */
export function NumberInput({
  value,
  min,
  max,
  onCommit,
  ...rest
}: Omit<BaseInput, "min" | "max" | "type"> & { value: number; min: number; max: number; onCommit: (v: number) => void }) {
  return (
    <CommitInput
      {...rest}
      type="number"
      inputMode="numeric"
      min={min}
      max={max}
      value={String(value)}
      onCommit={(raw) => {
        const n = Math.round(Number(raw));
        if (raw.trim() === "" || !Number.isFinite(n)) return;
        onCommit(Math.min(max, Math.max(min, n)));
      }}
    />
  );
}

export function Row({ label, hint, children, htmlFor }: { label: ReactNode; hint?: ReactNode; children: ReactNode; htmlFor?: string }) {
  return (
    <div className="setting-row">
      <div className="setting-text">
        <label className="setting-label" htmlFor={htmlFor}>
          {label}
        </label>
        {hint && <p className="setting-hint">{hint}</p>}
      </div>
      <div className="setting-control">{children}</div>
    </div>
  );
}
