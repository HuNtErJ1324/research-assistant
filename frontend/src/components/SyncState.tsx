/**
 * Small notices about local vs server state: the autosave indicator, the "changed elsewhere" conflict
 * banner of the autosaving editors (hooks/useAutosave.ts), and the notice shown when a background
 * refetch fails while the page keeps showing the data it already has.
 */
import { isNotFound } from "../api/client";
import type { SaveState } from "../hooks/useAutosave";
import { relTime } from "../lib/format";
import { Icon, Spinner } from "./Icon";
import { Markdown } from "./Markdown";

/** "Saving… / Saved / Not saved — retry" next to an autosaving editor's heading. */
export function SaveIndicator({ state, onRetry }: { state: SaveState; onRetry: () => void }) {
  switch (state) {
    case "saving":
      return (
        <span className="save-state">
          <Spinner size={12} /> Saving…
        </span>
      );
    case "saved":
      return (
        <span className="save-state ok">
          <Icon name="check" size={14} /> Saved
        </span>
      );
    case "dirty":
      return <span className="save-state">Editing…</span>;
    case "error":
      return (
        <button type="button" className="save-state err link-btn" onClick={onRetry}>
          <Icon name="alert" size={14} /> Not saved — retry
        </button>
      );
    case "conflict":
      return (
        <span className="save-state err">
          <Icon name="alert" size={14} /> Not saved
        </span>
      );
    default:
      return null;
  }
}

/** Unsaved local text vs a newer server copy: the user decides, nothing is overwritten silently. */
export function ConflictNotice({
  what,
  theirs,
  fromDraft = false,
  onKeepMine,
  onLoadTheirs,
}: {
  what: string; // e.g. "These notes"
  theirs: string;
  /** The local text is a draft kept from an earlier visit rather than edits made on this screen. */
  fromDraft?: boolean;
  onKeepMine: () => void;
  onLoadTheirs: () => void;
}) {
  return (
    <div className="callout callout-subtle sync-conflict" role="alert">
      <Icon name="alert" />
      <div className="callout-body">
        {fromDraft ? (
          <span>
            The text below was written here on an earlier visit and may not have reached the server, and the
            server's copy has changed since. Compare them before choosing.
          </span>
        ) : (
          <span>
            {what} changed on another device or tab while you were editing here. Your text below isn't saved
            yet.
          </span>
        )}
        <span className="sync-actions">
          <button type="button" className="btn btn-sm" onClick={onKeepMine} title="Save your text over the other version">
            Keep mine
          </button>
          <button
            type="button"
            className="btn btn-sm btn-ghost"
            title="Discard your unsaved text and load the other version"
            onClick={() => {
              if (window.confirm("Discard your unsaved text here and load the other version?")) onLoadTheirs();
            }}
          >
            Load theirs
          </button>
        </span>
        <details className="sync-theirs">
          <summary>Show the other version</summary>
          {theirs.trim() ? <Markdown className="small">{theirs}</Markdown> : <p className="muted small">(empty)</p>}
        </details>
      </div>
    </div>
  );
}

/** A background refetch failed after an earlier load: keep the page, say the data may be out of date. */
export function RefetchNotice({
  what,
  error,
  updatedAt,
  fetching,
  onRetry,
}: {
  what: string; // e.g. "this paper"
  error: unknown;
  updatedAt: number;
  fetching: boolean;
  onRetry: () => void;
}) {
  const msg = isNotFound(error)
    ? `The server no longer has ${what} (removed elsewhere?).`
    : `Couldn't refresh ${what}: ${error instanceof Error ? error.message : String(error)}`;
  return (
    <div className="callout callout-subtle refetch-notice" role="status">
      <Icon name="alert" />
      <div className="callout-body">
        <span>
          {msg} Showing the copy loaded {relTime(new Date(updatedAt).toISOString())}.
        </span>
        <button type="button" className="btn btn-sm" onClick={onRetry} disabled={fetching}>
          {fetching ? <Spinner size={12} /> : <Icon name="refresh" size={14} />} Retry
        </button>
      </div>
    </div>
  );
}
