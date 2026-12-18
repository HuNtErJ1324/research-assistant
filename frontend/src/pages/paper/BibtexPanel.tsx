import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, ApiError } from "../../api/client";
import { patchPaperEverywhere, qk } from "../../api/queries";
import type { PaperBibtex, PaperBibtexUpdate, PaperDetail } from "../../api/types";
import { Icon, Spinner } from "../../components/Icon";
import { useToast } from "../../components/Toast";
import { ErrorBox, SkeletonLines } from "../../components/ui";
import { copyText } from "../../lib/files";
import { BIBTEX_SOURCE_LABEL, CITE_KEY_RE, citeCommand } from "../../lib/format";
import { useElapsed } from "../../lib/hooks";

/** Write a BibTeX response into the caches that show its key / venue / DOI. */
function storeBibtex(qc: QueryClient, b: PaperBibtex): void {
  qc.setQueryData(qk.bibtex(b.paper_id), b);
  patchPaperEverywhere(qc, b.paper_id, { cite_key: b.cite_key, ...(b.venue ? { venue: b.venue } : {}) });
  if (b.doi) qc.setQueryData<PaperDetail>(qk.paper(b.paper_id), (old) => (old ? { ...old, doi: b.doi } : old));
  qc.invalidateQueries({ queryKey: ["project"] });
}

/** Collapsible BibTeX panel; the entry is fetched (and generated if missing) only when opened. */
export function BibtexPanel({ paper }: { paper: PaperDetail }) {
  const [open, setOpen] = useState(false);
  return (
    <details className="paper-section bibtex" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary className="section-title">
        BibTeX
        {paper.cite_key && <code className="summary-key">{paper.cite_key}</code>}
      </summary>
      {open && <BibtexBody paper={paper} />}
    </details>
  );
}

function BibtexBody({ paper }: { paper: PaperDetail }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [editing, setEditing] = useState(false);
  const editButton = useRef<HTMLButtonElement>(null);
  const wasEditing = useRef(false);
  // Closing the editor removes the focused control: put focus back on "Edit" (keeps Esc working in the drawer).
  useEffect(() => {
    if (wasEditing.current && !editing) editButton.current?.focus();
    wasEditing.current = editing;
  }, [editing]);
  const bib = useQuery({ queryKey: qk.bibtex(paper.id), queryFn: () => api.paperBibtex(paper.id), staleTime: 5 * 60_000 });

  // The GET assigns a key on first need: reflect it everywhere the paper is shown (once per response).
  const data = bib.data;
  useEffect(() => {
    if (data && data.cite_key !== paper.cite_key) storeBibtex(qc, data);
  }, [data, qc]); // paper.cite_key deliberately omitted: storeBibtex updates it

  const refresh = useMutation({
    mutationFn: () => api.refreshPaperBibtex(paper.id),
    onSuccess: (b) => {
      storeBibtex(qc, b);
      if (b.source === "user") toast.info("Kept your edited entry — refreshing never overwrites edits.");
      else toast.success(`BibTeX refreshed from ${BIBTEX_SOURCE_LABEL[b.source] ?? b.source}`);
    },
    onError: (err) => toast.error(`Couldn't refresh BibTeX: ${err.message}`),
  });
  const elapsed = useElapsed(refresh.isPending);

  const copy = async (text: string, what: string) => {
    if (await copyText(text)) toast.info(`Copied ${what}`);
    else toast.error("Couldn't copy — your browser blocked clipboard access.");
  };

  if (bib.isLoading) return <SkeletonLines lines={5} />;
  if (bib.isError) return <ErrorBox error={bib.error} onRetry={() => bib.refetch()} />;
  if (!data) return null;

  const cite = citeCommand([data.cite_key]);
  return (
    <div className="bib">
      <div className="bib-key-row">
        <span className="control-label">Cite key</span>
        <code className="bib-key">{data.cite_key}</code>
        <button type="button" className="icon-btn" aria-label="Copy cite key" title="Copy key" onClick={() => void copy(data.cite_key, "the cite key")}>
          <Icon name="copy" />
        </button>
      </div>
      {editing ? (
        <BibtexEditor b={data} onClose={() => setEditing(false)} />
      ) : (
        <>
          <pre className="bib-entry" tabIndex={0} aria-label="BibTeX entry">
            {data.bibtex}
          </pre>
          <div className="card-actions">
            <button type="button" className="btn btn-sm" onClick={() => void copy(data.bibtex, "the BibTeX entry")}>
              <Icon name="copy" /> Copy entry
            </button>
            <button type="button" className="btn btn-sm" onClick={() => void copy(cite, cite)}>
              <Icon name="quote" /> Copy {cite}
            </button>
            <button ref={editButton} type="button" className="btn btn-sm btn-ghost" onClick={() => setEditing(true)}>
              <Icon name="edit" /> Edit
            </button>
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => refresh.mutate()}
              disabled={refresh.isPending}
              title={data.source === "user" ? "Your edited entry is kept; refresh only looks for venue/DOI" : "Look the paper up again on DBLP / arXiv"}
            >
              {refresh.isPending ? <Spinner /> : <Icon name="refresh" />} Refresh
            </button>
          </div>
          <p className="muted small bib-source" aria-live="polite">
            {refresh.isPending
              ? `Looking it up on DBLP and arXiv… ${elapsed}s`
              : `Source: ${BIBTEX_SOURCE_LABEL[data.source] ?? data.source}${data.venue ? ` · ${data.venue}` : ""}${
                  data.source === "user" ? " — refresh keeps your edits" : ""
                }`}
          </p>
        </>
      )}
    </div>
  );
}

/** Edit the cite key and/or the entry. 409 = key taken, 422 = entry not parseable. */
function BibtexEditor({ b, onClose }: { b: PaperBibtex; onClose: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [key, setKey] = useState(b.cite_key);
  const [entry, setEntry] = useState(b.bibtex);
  const [error, setError] = useState<string | null>(null);
  const keyError = !key.trim()
    ? "A cite key is required."
    : !CITE_KEY_RE.test(key.trim())
      ? "Use letters, digits and _ : . - only (no spaces), at most 100 characters."
      : null;
  const entryError = !/^\s*@\w+\s*[{(]/.test(entry) ? "An entry starts with @type{key, …" : null;

  const save = useMutation({
    mutationFn: (req: PaperBibtexUpdate) => api.putPaperBibtex(b.paper_id, req),
    onSuccess: (nb) => {
      storeBibtex(qc, nb);
      toast.success("BibTeX saved");
      onClose();
    },
    onError: (err) => {
      const status = err instanceof ApiError ? err.status : 0;
      setError(
        status === 409
          ? `That cite key is taken: ${err.message}`
          : status === 422
            ? `The server couldn't use this entry: ${err.message}`
            : err.message,
      );
    },
  });

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (keyError || entryError) return;
    const req: PaperBibtexUpdate = {};
    if (key.trim() !== b.cite_key) req.cite_key = key.trim();
    if (entry !== b.bibtex) req.bibtex = entry;
    if (!Object.keys(req).length) {
      onClose();
      return;
    }
    setError(null);
    save.mutate(req);
  };

  return (
    <form
      className="bib-edit"
      onSubmit={submit}
      onKeyDown={(e) => {
        if (e.key === "Escape") {
          e.stopPropagation(); // keep the drawer open
          onClose();
        }
      }}
    >
      <label className="field">
        <span>Cite key</span>
        <input
          className="mono"
          value={key}
          spellCheck={false}
          autoCapitalize="off"
          autoCorrect="off"
          maxLength={100}
          aria-invalid={!!keyError}
          onChange={(e) => setKey(e.target.value)}
        />
      </label>
      {keyError && <p className="error-text small">{keyError}</p>}
      <label className="field">
        <span>Entry</span>
        <textarea
          className="mono bib-textarea"
          value={entry}
          spellCheck={false}
          rows={Math.min(22, Math.max(6, entry.split("\n").length + 1))}
          aria-invalid={!!entryError}
          onChange={(e) => setEntry(e.target.value)}
        />
      </label>
      {entryError && <p className="error-text small">{entryError}</p>}
      <p className="muted small">
        The entry's own key is replaced by the cite key on save. Edited entries are never overwritten by refreshes or
        syncs.
      </p>
      {error && (
        <p className="error-text small" role="alert">
          {error}
        </p>
      )}
      <div className="form-actions">
        <button type="submit" className="btn btn-sm btn-primary" disabled={!!keyError || !!entryError || save.isPending}>
          {save.isPending ? <Spinner /> : <Icon name="check" />} Save
        </button>
        <button type="button" className="btn btn-sm btn-ghost" onClick={onClose}>
          Cancel
        </button>
      </div>
    </form>
  );
}
