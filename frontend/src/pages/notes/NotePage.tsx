import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { api, isNotFound } from "../../api/client";
import { documentChanged, qk, storePaper, useDocument, useProjects } from "../../api/queries";
import type { Document, DocumentPaper } from "../../api/types";
import { DocKindBadge, SOURCE_KIND_ICON } from "../../components/DocBits";
import { Icon, Spinner } from "../../components/Icon";
import { Markdown } from "../../components/Markdown";
import { PaperLink } from "../../components/PaperNav";
import { ConflictNotice, RefetchNotice, SaveIndicator } from "../../components/SyncState";
import { useToast } from "../../components/Toast";
import { EmptyState, ErrorBox, Segmented, SkeletonLines } from "../../components/ui";
import { useAutosave, type SaveState } from "../../hooks/useAutosave";
import {
  authorsShort,
  DOC_KIND_LABEL,
  fmtDateTime,
  normalizeTitle,
  relTime,
  SOURCE_KIND_LABEL,
  yearOf,
} from "../../lib/format";
import { useDebounced } from "../../lib/hooks";

function BackLink() {
  return (
    <Link to="/notes" className="back-link">
      <Icon name="left" /> Notes
    </Link>
  );
}

/** /notes/:id — the editor for a note, or a read-only view of a synced document. */
export function NotePage() {
  const { id } = useParams<{ id: string }>();
  const did = id && /^\d+$/.test(id) ? Number(id) : null;
  const doc = useDocument(did);

  if (did == null || (doc.isError && isNotFound(doc.error) && !doc.data)) {
    return (
      <div className="page page-narrow">
        <BackLink />
        <EmptyState icon="alert" title="Not found">
          <p>This note or document may have been deleted, or its source removed.</p>
          <Link to="/notes" className="btn">
            All notes
          </Link>
        </EmptyState>
      </div>
    );
  }
  if (doc.isLoading) {
    return (
      <div className="page page-narrow" aria-busy="true">
        <BackLink />
        <div className="skeleton-line skeleton-title" />
        <SkeletonLines lines={8} />
      </div>
    );
  }
  if (!doc.data) {
    if (!doc.isError) return null;
    return (
      <div className="page page-narrow">
        <BackLink />
        <ErrorBox error={doc.error} onRetry={() => doc.refetch()} />
      </div>
    );
  }
  // A failed background refetch keeps the note (and unsaved text) on screen.
  const notice = doc.isError ? (
    <RefetchNotice
      what="this note"
      error={doc.error}
      updatedAt={doc.dataUpdatedAt}
      fetching={doc.isFetching}
      onRetry={() => void doc.refetch()}
    />
  ) : null;
  return doc.data.editable ? (
    <NoteEditor key={did} doc={doc.data} notice={notice} />
  ) : (
    <DocumentView doc={doc.data} notice={notice} />
  );
}

const STATE_ORDER: SaveState[] = ["error", "conflict", "saving", "dirty", "saved", "idle"];

/**
 * A note: title and markdown body autosave (hooks/useAutosave.ts) like paper notes; project and linked
 * papers save on change.
 */
function NoteEditor({ doc, notice }: { doc: Document; notice: ReactNode }) {
  const qc = useQueryClient();
  const toast = useToast();
  const location = useLocation();
  const fresh = (location.state as { fresh?: boolean } | null)?.fresh === true;
  const id = doc.id;
  const key = qk.document(id);
  const merge = (fields: Partial<Document>) => qc.setQueryData<Document>(key, (old) => (old ? { ...old, ...fields } : old));
  const paperIds = () => doc.papers.map((x) => x.paper.id);

  const title = useAutosave({
    key: `note-title:${id}`,
    serverValue: doc.title,
    delayMs: 800,
    normalize: normalizeTitle, // the server collapses whitespace
    save: async (value, keepalive) => {
      const v = normalizeTitle(value);
      if (!v) throw new Error("A note needs a title");
      const updated = await api.patchDocument(id, { title: v }, keepalive);
      merge({ title: updated.title, updated_at: updated.updated_at });
      documentChanged(qc, paperIds(), [doc.project?.id]); // lists and paper pages show the title
      return updated.title;
    },
    onError: (err) => toast.error(`Title not saved (kept on this device): ${err.message}`),
    onStale: () => void qc.invalidateQueries({ queryKey: key }),
  });

  const body = useAutosave({
    key: `note-body:${id}`,
    serverValue: doc.body,
    delayMs: 800,
    save: async (value, keepalive) => {
      const updated = await api.patchDocument(id, { body: value }, keepalive);
      // Take only the body fields: the answer's title may predate a title save still on its way.
      merge({ body: updated.body, excerpt: updated.excerpt, chars: updated.chars, updated_at: updated.updated_at });
      documentChanged(qc, [], [doc.project?.id]);
      return updated.body;
    },
    onError: (err) => toast.error(`Note not saved (kept on this device): ${err.message}`),
    onStale: () => void qc.invalidateQueries({ queryKey: key }),
  });

  // The title box may be cleared while typing; an empty title is never saved (the server needs one).
  const [blankTitle, setBlankTitle] = useState(false);
  const titleRef = useRef<HTMLInputElement>(null);
  const bodyRef = useRef<HTMLTextAreaElement>(null);
  const [mode, setMode] = useState<"edit" | "preview">(fresh || !doc.body.trim() ? "edit" : "preview");

  useEffect(() => {
    if (!fresh) return;
    titleRef.current?.focus();
    titleRef.current?.select();
  }, [fresh]);

  const combined = STATE_ORDER.find((s) => s === title.state || s === body.state) ?? "idle";
  const text = body.text;

  return (
    <div className="page page-narrow note-page">
      <BackLink />
      {notice}
      <header className="note-head">
        <p className="eyebrow">
          Note{doc.origin === "mcp" ? " · written by an agent" : ""}
        </p>
        <div className="note-title-row">
          <input
            ref={titleRef}
            className="note-title-input"
            aria-label="Title"
            maxLength={300}
            value={blankTitle ? "" : title.text}
            placeholder="Title"
            onChange={(e) => {
              const v = e.target.value;
              if (!normalizeTitle(v)) setBlankTitle(true);
              else {
                setBlankTitle(false);
                title.change(v);
              }
            }}
            onBlur={() => {
              setBlankTitle(false);
              title.flush();
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                if (mode === "edit") bodyRef.current?.focus();
                else e.currentTarget.blur();
              }
            }}
          />
          <span aria-live="polite" className="note-save">
            <SaveIndicator
              state={combined}
              onRetry={() => {
                title.flush();
                body.flush();
              }}
            />
          </span>
        </div>
        <div className="meta">
          <span title={fmtDateTime(doc.created_at)}>created {relTime(doc.created_at)}</span>
          <span title={fmtDateTime(doc.updated_at)}>edited {relTime(doc.updated_at)}</span>
        </div>
      </header>
      {title.conflict !== null && (
        <ConflictNotice
          what="The title"
          theirs={title.conflict}
          fromDraft={title.conflictFromDraft}
          onKeepMine={title.keepMine}
          onLoadTheirs={title.loadTheirs}
        />
      )}

      <section className="paper-controls card note-controls" aria-label="Project and papers">
        <ProjectControl doc={doc} />
        <div className="control control-wide">
          <span className="control-label" id="note-papers-label">
            Papers
          </span>
          <LinkedPapers doc={doc} />
        </div>
      </section>

      <section className="paper-section notes" aria-labelledby="note-body-h">
        <div className="section-head">
          <h2 id="note-body-h" className="section-title">
            Text
          </h2>
          <Segmented
            label="Note view"
            size="sm"
            value={mode}
            options={[
              { value: "edit", label: "Write" },
              { value: "preview", label: "Preview" },
            ]}
            onChange={setMode}
          />
        </div>
        {body.conflict !== null && (
          <ConflictNotice
            what="This note"
            theirs={body.conflict}
            fromDraft={body.conflictFromDraft}
            onKeepMine={body.keepMine}
            onLoadTheirs={body.loadTheirs}
          />
        )}
        {mode === "edit" ? (
          <textarea
            ref={bodyRef}
            className="notes-input note-body-input"
            aria-label="Note (markdown)"
            placeholder="Markdown and $math$ supported. Saved automatically."
            value={text}
            rows={Math.min(40, Math.max(12, text.split("\n").length + 2))}
            onChange={(e) => body.change(e.target.value)}
            onBlur={body.flush}
          />
        ) : text.trim() ? (
          <div className="notes-preview" onDoubleClick={() => setMode("edit")}>
            <Markdown>{text}</Markdown>
          </div>
        ) : (
          <p className="muted">
            Empty.{" "}
            <button type="button" className="link-btn" onClick={() => setMode("edit")}>
              Write something
            </button>
          </p>
        )}
      </section>

      <DeleteNote
        doc={doc}
        onDeleted={() => {
          title.discard();
          body.discard();
        }}
      />
    </div>
  );
}

function ProjectControl({ doc }: { doc: Document }) {
  const qc = useQueryClient();
  const toast = useToast();
  const projects = useProjects();
  const current = doc.project?.id ?? null;
  const set = useMutation({
    mutationFn: (project_id: number | null) => api.patchDocument(doc.id, { project_id }),
    onSuccess: (updated, project_id) => {
      qc.setQueryData<Document>(qk.document(doc.id), (old) =>
        old ? { ...old, project: updated.project, updated_at: updated.updated_at } : old,
      );
      documentChanged(qc, [], [current, project_id]);
      toast.success(updated.project ? `Moved to ${updated.project.name}` : "Removed from the project");
    },
    onError: (err) => toast.error(`Couldn't change the project: ${err.message}`),
  });
  const options = (projects.data ?? []).filter((p) => p.status !== "archived" || p.id === current);
  return (
    <div className="control">
      <label className="control-label" htmlFor="note-project">
        Project
      </label>
      <span className="note-project">
        <select
          id="note-project"
          value={set.isPending ? (set.variables ?? "") : (current ?? "")}
          disabled={set.isPending}
          onChange={(e) => set.mutate(e.target.value ? Number(e.target.value) : null)}
        >
          <option value="">No project</option>
          {doc.project && !options.some((p) => p.id === doc.project!.id) && (
            <option value={doc.project.id}>{doc.project.name}</option>
          )}
          {options.map((p) => (
            <option key={p.id} value={p.id}>
              {p.name}
            </option>
          ))}
        </select>
        {set.isPending && <Spinner size={14} />}
        {doc.project && !set.isPending && (
          <Link to={`/projects/${doc.project.id}`} className="small">
            Open
          </Link>
        )}
      </span>
    </div>
  );
}

const looksLikeRef = (s: string) => /^(\d{4}\.\d{4,5}(v\d+)?|[a-z-]+(\.[A-Z]{2})?\/\d{7}|https?:\/\/\S+|10\.\d{4,9}\/\S+)$/i.test(s.trim());

/** Papers the note is about (editable), plus papers its text cites (read-only). */
function LinkedPapers({ doc }: { doc: Document }) {
  const qc = useQueryClient();
  const toast = useToast();
  const about = doc.papers.filter((x) => x.relation === "about");
  const cites = doc.papers.filter((x) => x.relation === "cites");
  const aboutIds = about.map((x) => x.paper.id);
  const linked = new Set(doc.papers.map((x) => x.paper.id));
  const [text, setText] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [missing, setMissing] = useState<string | null>(null); // a reference that isn't in the library
  const dq = useDebounced(text.trim(), 250);

  const setPapers = useMutation({
    mutationFn: (paper_ids: string[]) => api.patchDocument(doc.id, { paper_ids }),
    onSuccess: (updated) => {
      qc.setQueryData<Document>(qk.document(doc.id), (old) =>
        old ? { ...old, papers: updated.papers, paper_count: updated.paper_count, updated_at: updated.updated_at } : old,
      );
      documentChanged(qc, [...doc.papers.map((x) => x.paper.id), ...updated.papers.map((x) => x.paper.id)], [doc.project?.id]);
    },
  });

  const results = useQuery({
    queryKey: ["note-paper-picker", dq],
    queryFn: ({ signal }) => api.papers({ q: dq, status: "all", sort: "relevance", order: "desc", limit: 6 }, signal),
    enabled: dq.length >= 2 && !looksLikeRef(dq),
    placeholderData: (prev) => prev,
    staleTime: 15_000,
  });
  const options = dq.length >= 2 && !looksLikeRef(dq) ? (results.data?.items ?? []).filter((h) => !linked.has(h.id)) : [];

  const link = async (ref: string) => {
    setError(null);
    setMissing(null);
    try {
      await setPapers.mutateAsync([...aboutIds, ref]);
      setText("");
    } catch (err) {
      if (isNotFound(err) && /paper/i.test((err as Error).message)) setMissing(ref);
      else setError((err as Error).message);
    }
  };

  const addAndLink = useMutation({
    mutationFn: async (ref: string) => {
      const { paper } = await api.addPaper({ ref, status: "to_read" });
      storePaper(qc, paper);
      qc.invalidateQueries({ queryKey: ["papers"] });
      qc.invalidateQueries({ queryKey: qk.status });
      await setPapers.mutateAsync([...aboutIds, paper.id]);
      return paper;
    },
    onSuccess: (paper) => {
      setMissing(null);
      setText("");
      toast.success(`Added “${paper.title}” to your library (To read) and linked it`);
    },
    onError: (err) => setError(err.message),
  });

  const unlink = (dp: DocumentPaper) =>
    setPapers.mutate(
      aboutIds.filter((x) => x !== dp.paper.id),
      { onError: (err) => toast.error(`Couldn't unlink: ${err.message}`) },
    );

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const t = text.trim();
    if (t && !setPapers.isPending) void link(t);
  };

  return (
    <div className="linked-papers">
      {doc.papers.length === 0 ? (
        <p className="muted small">No papers linked. Link the papers this note is about — it then shows on their pages.</p>
      ) : (
        <ul className="compact-list linked-list" aria-labelledby="note-papers-label">
          {about.map((dp) => (
            <LinkedPaperRow key={dp.paper.id} dp={dp} busy={setPapers.isPending} onUnlink={() => unlink(dp)} />
          ))}
          {cites.map((dp) => (
            <LinkedPaperRow key={`c-${dp.paper.id}`} dp={dp} busy={false} />
          ))}
        </ul>
      )}
      <form className="repo-add" onSubmit={submit}>
        <input
          aria-label="Link a paper: search your library, or paste an arXiv id or URL"
          placeholder="Search your library, or paste an arXiv id / URL"
          spellCheck={false}
          autoCapitalize="off"
          autoCorrect="off"
          value={text}
          onChange={(e) => {
            setText(e.target.value);
            setError(null);
            setMissing(null);
          }}
        />
        <button type="submit" className="btn btn-sm" disabled={!text.trim() || setPapers.isPending}>
          {setPapers.isPending && !addAndLink.isPending ? <Spinner /> : <Icon name="link" />} Link
        </button>
      </form>
      {options.length > 0 && (
        <ul className="picker-list link-options" aria-label="Matching library papers">
          {options.map((h) => (
            <li key={h.id} className="picker-row">
              <button type="button" className="link-option" disabled={setPapers.isPending} onClick={() => void link(h.id)}>
                <span className="picker-title">{h.title}</span>
                <span className="muted small">{[authorsShort(h.authors, 2), h.venue, yearOf(h.published_date)].filter(Boolean).join(" · ")}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
      {missing && (
        <p className="small" role="alert">
          “{missing}” isn't in your library.{" "}
          <button type="button" className="link-btn" disabled={addAndLink.isPending} onClick={() => addAndLink.mutate(missing)}>
            {addAndLink.isPending ? "Adding…" : "Add it to the library and link it"}
          </button>
        </p>
      )}
      {error && (
        <p className="error-text small" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}

function LinkedPaperRow({ dp, busy, onUnlink }: { dp: DocumentPaper; busy: boolean; onUnlink?: () => void }) {
  const p = dp.paper;
  return (
    <li className="linked-paper">
      <div className="linked-main">
        <PaperLink id={p.id} className="paper-title-sm">
          {p.title}
        </PaperLink>
        <span className="muted small">{[authorsShort(p.authors, 2), p.venue, yearOf(p.published_date)].filter(Boolean).join(" · ")}</span>
      </div>
      {dp.relation === "cites" && (
        <span className="pill" title="Cited in the text">
          cited
        </span>
      )}
      {onUnlink && (
        <button type="button" className="icon-btn" aria-label={`Unlink ${p.title}`} title="Unlink paper" disabled={busy} onClick={onUnlink}>
          <Icon name="x" />
        </button>
      )}
    </li>
  );
}

function DeleteNote({ doc, onDeleted }: { doc: Document; onDeleted: () => void }) {
  const qc = useQueryClient();
  const toast = useToast();
  const navigate = useNavigate();
  const del = useMutation({
    mutationFn: () => api.deleteDocument(doc.id),
    onSuccess: () => {
      onDeleted(); // nothing left to save
      qc.removeQueries({ queryKey: qk.document(doc.id) });
      documentChanged(qc, doc.papers.map((x) => x.paper.id), [doc.project?.id]);
      toast.success(`Deleted “${doc.title}”`);
      navigate("/notes");
    },
    onError: (err) => toast.error(`Couldn't delete: ${err.message}`),
  });
  return (
    <div className="danger-zone">
      <button
        type="button"
        className="btn btn-ghost btn-sm btn-danger"
        disabled={del.isPending}
        onClick={() => {
          if (window.confirm(`Delete the note “${doc.title}”? This can't be undone.`)) del.mutate();
        }}
      >
        {del.isPending ? <Spinner /> : <Icon name="trash" />} Delete note
      </button>
    </div>
  );
}

const BODY_HEADING: Record<string, string> = { latex: "LaTeX source", bibtex: "BibTeX", markdown: "Text", text: "Text" };

/** A synced document (Google Drive, git, Zotero): read-only here, with a link to the original. */
function DocumentView({ doc, notice }: { doc: Document; notice: ReactNode }) {
  const cited = doc.papers;
  const where = doc.source
    ? `${SOURCE_KIND_LABEL[doc.source.kind]} (${doc.source.name})`
    : doc.kind === "zotero_note"
      ? "Zotero"
      : "its source";
  return (
    <div className="page page-narrow">
      <BackLink />
      {notice}
      <article className="doc-view">
        <header className="paper-head">
          <p className="eyebrow">{DOC_KIND_LABEL[doc.kind]}</p>
          <h1 className="paper-title paper-title-xl">{doc.title}</h1>
          <div className="meta">
            <DocKindBadge kind={doc.kind} />
            {doc.source && (
              <span title={`${SOURCE_KIND_LABEL[doc.source.kind]} source`}>
                <Icon name={SOURCE_KIND_ICON[doc.source.kind]} size={13} />
                <Link to="/settings#sources">{doc.source.name}</Link>
              </span>
            )}
            {doc.kind === "zotero_note" && (
              <span>
                <Icon name="zotero" size={13} /> Zotero
              </span>
            )}
            {doc.project && (
              <span>
                <Icon name="projects" size={13} />
                <Link to={`/projects/${doc.project.id}`}>{doc.project.name}</Link>
              </span>
            )}
            {doc.modified_at && <span title={fmtDateTime(doc.modified_at)}>changed {relTime(doc.modified_at)}</span>}
            <span title={fmtDateTime(doc.updated_at)}>synced {relTime(doc.updated_at)}</span>
          </div>
          {doc.url && (
            <div className="link-row">
              <a className="btn btn-sm" href={doc.url} target="_blank" rel="noopener noreferrer">
                <Icon name="external" /> Open original
              </a>
            </div>
          )}
        </header>

        <div className="callout callout-subtle">
          <Icon name="info" />
          <div className="callout-body">
            <span>Read-only here: it mirrors {where}. Edit the original — changes arrive with the next sync.</span>
          </div>
        </div>

        {cited.length > 0 && (
          <section className="paper-section" aria-labelledby="doc-papers-h">
            <h2 id="doc-papers-h" className="section-title">
              {cited.every((x) => x.relation === "cites") ? "Cited papers" : "Papers"} <span className="count">{cited.length}</span>
            </h2>
            <ul className="compact-list linked-list">
              {cited.map((dp) => (
                <LinkedPaperRow key={`${dp.relation}-${dp.paper.id}`} dp={dp} busy={false} />
              ))}
            </ul>
          </section>
        )}

        <section className="paper-section" aria-labelledby="doc-body-h">
          <h2 id="doc-body-h" className="section-title">
            {BODY_HEADING[doc.format] ?? "Text"}
          </h2>
          {!doc.body.trim() ? (
            <p className="muted">(empty)</p>
          ) : doc.format === "markdown" ? (
            <div className="doc-body">
              <Markdown>{doc.body}</Markdown>
            </div>
          ) : (
            <pre className="doc-pre">{doc.body}</pre>
          )}
        </section>
      </article>
    </div>
  );
}
