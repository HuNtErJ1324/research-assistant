/**
 * Debounced autosave for a long text field that lives on the server (paper notes, project
 * descriptions), shared by the editors so they behave the same:
 *
 * * Saves run one at a time, so an older value can never land after a newer one.
 * * Newer server values (another device, another tab) are adopted while there are no unsaved local
 *   edits. When both sides changed, the local text is kept, autosave stops and `conflict` holds the
 *   server's value until the user picks "keep mine" (overwrite) or "load theirs" (discard local text).
 * * A late response carrying a value this tab already replaced with its own save is recognised as such
 *   (not as news from another device) and triggers a refetch instead.
 * * Pending edits are flushed when the editor unmounts (a normal fetch, which outlives the component)
 *   and when the page is hidden (keepalive, which outlives the page, but only for bodies browsers
 *   accept: keepalive requests are limited to 64 KiB).
 * * Until the server has the text, it is also kept in localStorage; the next mount offers it again
 *   (saved right away, or as a conflict if the server changed meanwhile). So a failed flush, a killed
 *   PWA or a body too big for keepalive never loses the edit.
 *
 * The owning component must be remounted (keyed) when `key` changes.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { readLocal, useLatest, writeLocal } from "../lib/hooks";

export type SaveState = "idle" | "dirty" | "saving" | "saved" | "error" | "conflict";

export interface AutosaveOptions {
  /** Identifies the field across mounts (draft storage, late-response detection), e.g. "notes:<paper id>". */
  key: string;
  /** The field's value in the latest server data. */
  serverValue: string;
  /** Store `value` on the server and resolve to the value it stored. `keepalive`: page-hide flush. */
  save: (value: string, keepalive: boolean) => Promise<string>;
  onError?: (err: Error) => void;
  /** The cached server value is older than this tab's last save (a late response): refetch it. */
  onStale?: () => void;
  delayMs?: number;
  /** How the server normalises the value (e.g. trims it), so equivalent text isn't an edit. */
  normalize?: (value: string) => string;
}

export interface Autosave {
  text: string;
  /** The textarea's onChange. */
  change: (value: string) => void;
  /** Save now (blur, retry). */
  flush: () => void;
  state: SaveState;
  /** The server's newer value while it conflicts with unsaved local text; null otherwise. */
  conflict: string | null;
  /**
   * The conflicting local text is a draft kept from an earlier visit (e.g. flushed as the tab closed),
   * not edits made on this screen: it may or may not have reached the server before the server's copy
   * changed again.
   */
  conflictFromDraft: boolean;
  /** Overwrite the server's newer value with the local text. */
  keepMine: () => void;
  /** Discard the local text and take the server's value. */
  loadTheirs: () => void;
  /** Forget unsaved local text and its draft without saving (the record was deleted). */
  discard: () => void;
}

/** Browsers reject keepalive bodies over 64 KiB (shared by all in-flight keepalive requests). */
export const KEEPALIVE_MAX_BYTES = 60_000;
/** How long a value this tab replaced is treated as "late" when it shows up again. */
const LATE_MS = 2 * 60_000;
const DRAFT_PREFIX = "ra-draft:";

interface Draft {
  text: string; // the unsaved local text
  base: string; // the server value it was written against
}

function readDraft(key: string): Draft | null {
  const raw = readLocal(DRAFT_PREFIX + key);
  if (!raw) return null;
  try {
    const d = JSON.parse(raw) as Partial<Draft>;
    return typeof d.text === "string" && typeof d.base === "string" ? { text: d.text, base: d.base } : null;
  } catch {
    return null;
  }
}

function writeDraft(key: string, draft: Draft | null): void {
  writeLocal(DRAFT_PREFIX + key, draft ? JSON.stringify(draft) : null);
}

/** Per key: server values this tab overwrote with its own saves, newest first. */
const replaced = new Map<string, { value: string; at: number }[]>();

function recentReplaced(key: string): { value: string; at: number }[] {
  const now = Date.now();
  return (replaced.get(key) ?? []).filter((e) => now - e.at < LATE_MS);
}

function noteSaved(key: string, from: string, to: string): void {
  const list = recentReplaced(key).filter((e) => e.value !== from && e.value !== to);
  if (from !== to) list.unshift({ value: from, at: Date.now() });
  if (list.length) replaced.set(key, list.slice(0, 8));
  else replaced.delete(key);
}

/** True (once) when `value` is one this tab replaced recently: a late response, not a newer value. */
function takeLate(key: string, value: string): boolean {
  const list = recentReplaced(key);
  const i = list.findIndex((e) => e.value === value);
  if (i >= 0) list.splice(i, 1);
  if (list.length) replaced.set(key, list);
  else replaced.delete(key);
  return i >= 0;
}

function jsonBytes(value: string): number {
  return new TextEncoder().encode(JSON.stringify(value)).length;
}

const identity = (v: string) => v;

export function useAutosave(opts: AutosaveOptions): Autosave {
  const { key, serverValue, delayMs = 800 } = opts;
  const saveFn = useLatest(opts.save);
  const onError = useLatest(opts.onError);
  const onStale = useLatest(opts.onStale);
  const normalize = useLatest(opts.normalize ?? identity);

  // Start from an unsaved draft of this field when one exists and differs from the server copy.
  const [initial] = useState(() => {
    const draft = readDraft(key);
    if (draft && (opts.normalize ?? identity)(draft.text) !== serverValue) return draft;
    if (draft) writeDraft(key, null);
    return { text: serverValue, base: serverValue };
  });
  const [text, setText] = useState(initial.text);
  const [state, setStateRaw] = useState<SaveState>("idle");
  const [conflict, setConflictRaw] = useState<string | null>(null);
  const [conflictFromDraft, setConflictFromDraft] = useState(false);

  const latest = useRef(initial.text); // local text
  const base = useRef(initial.base); // server value the local text was written against
  const restored = useRef(initial.text !== serverValue); // started from a draft the server lacks
  const fromDraft = useRef(restored.current); // ...and no save or user choice has settled it yet
  const server = useRef(serverValue); // latest server value seen (props)
  const conflictRef = useRef<string | null>(null);
  const busy = useRef(false); // a save is on the wire
  const missed = useRef(false); // server values arrived while busy
  const timer = useRef<number | undefined>(undefined);
  const chain = useRef<Promise<void>>(Promise.resolve());
  const mounted = useRef(true);

  const setState = useCallback((s: SaveState | ((prev: SaveState) => SaveState)) => {
    if (mounted.current) setStateRaw(s);
  }, []);
  const setConflict = useCallback((v: string | null) => {
    conflictRef.current = v;
    if (mounted.current) setConflictRaw(v);
  }, []);

  const dirty = useCallback(() => normalize.current(latest.current) !== base.current, [normalize]);

  const run = useCallback(
    async (keepalive: boolean) => {
      if (conflictRef.current !== null) return; // the user decides first
      const value = latest.current;
      if (!dirty()) {
        setState((s) => (s === "dirty" || s === "error" ? "saved" : s));
        return;
      }
      const from = base.current;
      writeDraft(key, { text: value, base: from });
      busy.current = true;
      setState("saving");
      let ok = false;
      try {
        const stored = await saveFn.current(value, keepalive && jsonBytes(value) < KEEPALIVE_MAX_BYTES);
        ok = true;
        fromDraft.current = false;
        noteSaved(key, from, stored);
        base.current = stored;
        if (dirty()) {
          writeDraft(key, { text: latest.current, base: stored });
          setState("dirty");
        } else {
          writeDraft(key, null);
          setState("saved");
        }
      } catch (err) {
        setState("error");
        onError.current?.(err as Error);
      } finally {
        busy.current = false;
      }
      // Values seen while our PATCH was on the wire may predate it; after a success the caller has
      // stored the server's answer, so only re-check them when nothing was written.
      if (missed.current) {
        missed.current = false;
        if (!ok) reconcileRef.current(server.current);
      }
    },
    [key, dirty, saveFn, onError, setState],
  );

  const flush = useCallback(
    (keepalive = false) => {
      window.clearTimeout(timer.current);
      chain.current = chain.current.then(() => run(keepalive));
    },
    [run],
  );

  const schedule = useCallback(() => {
    window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => flush(), delayMs);
  }, [flush, delayMs]);

  /** Bring a server value in: adopt it, ignore it (late), or report a conflict. */
  const reconcile = (incoming: string) => {
    if (busy.current) {
      missed.current = true;
      return;
    }
    if (takeLate(key, incoming)) {
      onStale.current?.();
      return;
    }
    const hadConflict = conflictRef.current !== null;
    if (incoming === base.current) {
      if (hadConflict) {
        setConflict(null);
        if (dirty()) {
          setState("dirty");
          schedule();
        }
      }
      return;
    }
    if (normalize.current(latest.current) === incoming) {
      // Both sides hold the same text now.
      base.current = incoming;
      fromDraft.current = false;
      window.clearTimeout(timer.current);
      writeDraft(key, null);
      if (hadConflict) setConflict(null);
      setState((s) => (s === "idle" || s === "saving" ? s : "saved"));
      return;
    }
    if (!dirty()) {
      base.current = incoming;
      latest.current = incoming;
      setText(incoming);
      if (hadConflict) setConflict(null);
      return;
    }
    // Unsaved local edits, and the server moved on: never overwrite it silently.
    window.clearTimeout(timer.current);
    writeDraft(key, { text: latest.current, base: base.current });
    if (mounted.current) setConflictFromDraft(fromDraft.current);
    setConflict(incoming);
    setState("conflict");
  };
  const reconcileRef = useLatest(reconcile);

  useEffect(() => {
    server.current = serverValue;
    reconcileRef.current(serverValue);
    // A draft restored at mount: save it after the usual delay, which gives the refetch that follows
    // a mount from cached data time to reveal a newer server copy (→ conflict instead).
    if (restored.current) {
      restored.current = false;
      if (conflictRef.current === null && dirty()) {
        setState("dirty");
        schedule();
      }
    }
  }, [serverValue, reconcileRef, dirty, schedule, setState]);

  useEffect(() => {
    mounted.current = true;
    const onHide = (e: Event) => {
      if (e.type === "visibilitychange" && document.visibilityState !== "hidden") return;
      if (!dirty()) return;
      writeDraft(key, { text: latest.current, base: base.current });
      if (conflictRef.current === null) flush(true);
    };
    document.addEventListener("visibilitychange", onHide);
    window.addEventListener("pagehide", onHide);
    return () => {
      document.removeEventListener("visibilitychange", onHide);
      window.removeEventListener("pagehide", onHide);
      mounted.current = false;
      if (dirty()) {
        writeDraft(key, { text: latest.current, base: base.current });
        // An in-app unmount: a normal fetch keeps running after the component is gone (and has no
        // 64 KiB limit). The draft covers the case where it fails.
        if (conflictRef.current === null) flush(false);
      } else {
        window.clearTimeout(timer.current);
      }
    };
  }, [key, dirty, flush]);

  const change = (value: string) => {
    setText(value);
    latest.current = value;
    if (conflictRef.current !== null) {
      writeDraft(key, { text: value, base: base.current });
      return;
    }
    setState("dirty");
    schedule();
  };

  const keepMine = () => {
    const theirs = conflictRef.current;
    if (theirs === null) return;
    base.current = theirs; // the local text now deliberately replaces this server value
    fromDraft.current = false;
    setConflict(null);
    setState("dirty");
    flush();
  };

  const loadTheirs = () => {
    const theirs = conflictRef.current;
    if (theirs === null) return;
    window.clearTimeout(timer.current);
    base.current = theirs;
    latest.current = theirs;
    fromDraft.current = false;
    setText(theirs);
    writeDraft(key, null);
    setConflict(null);
    setState("idle");
  };

  const discard = () => {
    window.clearTimeout(timer.current);
    latest.current = base.current;
    writeDraft(key, null);
    if (conflictRef.current !== null) setConflict(null);
  };

  return { text, change, flush: () => flush(), state, conflict, conflictFromDraft, keepMine, loadTheirs, discard };
}
