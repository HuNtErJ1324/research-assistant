import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, isNotFound } from "../api/client";
import {
  isQaStale,
  patchPaperEverywhere,
  QA_STALE_MS,
  qk,
  useClaudeBlocked,
  usePaper,
  usePatchPaper,
  useTags,
} from "../api/queries";
import type { PaperDetail, PaperQA } from "../api/types";
import { ConnectClaude } from "../components/ConnectClaude";
import { Icon, Spinner } from "../components/Icon";
import { Markdown } from "../components/Markdown";
import { usePaperNav } from "../components/PaperNav";
import { ConflictNotice, RefetchNotice, SaveIndicator } from "../components/SyncState";
import { useToast } from "../components/Toast";
import {
  ChipsInput,
  EmptyState,
  ErrorBox,
  Segmented,
  SkeletonLines,
  Stars,
  StatusSelect,
} from "../components/ui";
import { useAutosave } from "../hooks/useAutosave";
import {
  alphaxivUrl,
  arxivAbsUrl,
  fmtDate,
  fmtDateTime,
  FEEDBACK_LABEL,
  pdfUrl,
  PRIORITY_LABEL,
  relTime,
  SECTION_LABEL,
} from "../lib/format";
import { useElapsed, useNow } from "../lib/hooks";
import { AnnotationsSection } from "./paper/Annotations";
import { BibtexPanel } from "./paper/BibtexPanel";
import { FullTextSection } from "./paper/FullText";
import { PaperDocuments } from "./paper/PaperDocuments";
import { PaperProjects } from "./paper/PaperProjects";

/** The paper id from a "/paper/*" route (ids may contain "/"; the URL carries them encoded). */
export function usePaperIdParam(): string {
  const raw = useParams()["*"] ?? "";
  if (!raw.includes("%")) return raw;
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

export function PaperPage() {
  const id = usePaperIdParam();
  return (
    <div className="page page-narrow">
      <Link to="/library" className="back-link">
        <Icon name="left" /> Library
      </Link>
      <PaperView id={id} />
    </div>
  );
}

export function PaperView({ id, inDrawer = false }: { id: string; inDrawer?: boolean }) {
  const paper = usePaper(id);

  if (paper.isLoading) {
    return (
      <div className="paper-view" aria-busy="true">
        <div className="skeleton-line skeleton-title" />
        <SkeletonLines lines={6} />
      </div>
    );
  }
  if (!paper.data) {
    if (!paper.isError) return null;
    return isNotFound(paper.error) ? (
      <EmptyState icon="alert" title="Paper not found">
        <p>It may have been removed from the library.</p>
      </EmptyState>
    ) : (
      <ErrorBox error={paper.error} onRetry={() => paper.refetch()} />
    );
  }
  // A failed background refetch keeps the paper (and any unsaved notes) on screen.
  return (
    <>
      {paper.isError && (
        <RefetchNotice
          what="this paper"
          error={paper.error}
          updatedAt={paper.dataUpdatedAt}
          fetching={paper.isFetching}
          onRetry={() => void paper.refetch()}
        />
      )}
      <PaperContent key={paper.data.id} p={paper.data} inDrawer={inDrawer} />
    </>
  );
}

function PaperContent({ p, inDrawer }: { p: PaperDetail; inDrawer: boolean }) {
  const patch = usePatchPaper();
  const tags = useTags();
  const absUrl = alphaxivUrl(p);
  const arxiv = arxivAbsUrl(p.arxiv_id);
  const pdf = pdfUrl(p);
  const customFolders = p.folders;

  return (
    <article className="paper-view">
      <header className="paper-head">
        <h1 className="paper-title paper-title-xl">{p.title}</h1>
        <AuthorList authors={p.authors} />
        {p.orgs.length > 0 && <p className="muted small">{p.orgs.join(" · ")}</p>}
        <div className="meta">
          {p.venue && <span className="venue">{p.venue}</span>}
          {p.published_date && <span>Published {fmtDate(p.published_date)}</span>}
          {p.arxiv_id && <span className="mono">arXiv:{p.arxiv_id}</span>}
          {p.doi && !p.doi.toLowerCase().startsWith("10.48550/arxiv.") && (
            <a className="mono doi-link" href={`https://doi.org/${p.doi}`} target="_blank" rel="noopener noreferrer">
              doi:{p.doi}
            </a>
          )}
          {p.est_minutes != null && <span>~{p.est_minutes} min read</span>}
          <span>Added {fmtDate(p.added_at)}</span>
        </div>
        {p.categories.length > 0 && (
          <div className="chips">
            {p.categories.map((c) => (
              <span key={c} className="chip chip-soft mono">
                {c}
              </span>
            ))}
          </div>
        )}
        <div className="link-row">
          {absUrl && (
            <a className="btn btn-sm" href={absUrl} target="_blank" rel="noopener noreferrer">
              <Icon name="external" /> alphaXiv
            </a>
          )}
          {arxiv && (
            <a className="btn btn-sm" href={arxiv} target="_blank" rel="noopener noreferrer">
              <Icon name="external" /> arXiv
            </a>
          )}
          {pdf && (
            <a className="btn btn-sm" href={pdf} target="_blank" rel="noopener noreferrer">
              <Icon name="pdf" /> PDF
            </a>
          )}
          {p.zotero_url && (
            <a className="btn btn-sm" href={p.zotero_url} target="_blank" rel="noopener noreferrer">
              <Icon name="zotero" /> Open in Zotero
            </a>
          )}
        </div>
      </header>

      <section className="paper-controls card" aria-label="Reading status">
        <div className="control">
          <span className="control-label">Status</span>
          <StatusSelect value={p.status} onChange={(status) => patch.mutate({ id: p.id, patch: { status } })} />
        </div>
        <div className="control">
          <span className="control-label">Priority</span>
          <Segmented
            label="Priority"
            size="sm"
            value={String(p.priority)}
            options={PRIORITY_LABEL.map((l, i) => ({ value: String(i), label: i === 0 ? "–" : l, title: l }))}
            onChange={(v) => patch.mutate({ id: p.id, patch: { priority: Number(v) } })}
          />
        </div>
        <div className="control">
          <span className="control-label">Rating</span>
          <Stars value={p.rating} onChange={(rating) => patch.mutate({ id: p.id, patch: { rating } })} />
        </div>
        <div className="control control-wide">
          <span className="control-label">Tags</span>
          <ChipsInput
            label="Tags"
            value={p.tags}
            placeholder="add tag…"
            suggestions={(tags.data ?? []).map((t) => t.tag)}
            normalize={(s) => s.trim().toLowerCase().replace(/^#/, "")}
            onChange={(next) => patch.mutate({ id: p.id, patch: { tags: next } })}
          />
        </div>
        {(p.started_at || p.finished_at) && (
          <p className="muted small control-wide">
            {p.started_at && <>Started {fmtDate(p.started_at)}. </>}
            {p.finished_at && <>Finished {fmtDate(p.finished_at)}.</>}
          </p>
        )}
      </section>

      <PaperProjects paper={p} />

      {p.abstract && (
        <section className="paper-section" aria-labelledby="abs-h">
          <h2 id="abs-h" className="section-title">
            Abstract
          </h2>
          <Markdown className="abstract">{p.abstract}</Markdown>
        </section>
      )}

      <AnnotationsSection paper={p} />

      <NotesEditor paper={p} />

      <PaperDocuments paper={p} />

      <BibtexPanel paper={p} />

      {customFolders.length > 0 && (
        <section className="paper-section" aria-labelledby="folders-h">
          <h2 id="folders-h" className="section-title">
            alphaXiv folders
          </h2>
          <div className="chips">
            {customFolders.map((f) => (
              <Link key={f.folder_id} to={`/library?status=all&folder=${encodeURIComponent(f.folder_id)}`} className="chip chip-folder">
                {f.name}
              </Link>
            ))}
          </div>
        </section>
      )}

      <OverviewSection paper={p} />
      <AskSection paper={p} />
      <FullTextSection paper={p} />

      {p.brief_mentions.length > 0 && (
        <section className="paper-section" aria-labelledby="mentions-h">
          <h2 id="mentions-h" className="section-title">
            In your briefs
          </h2>
          <ul className="mentions">
            {p.brief_mentions.map((m, i) => (
              <li key={`${m.brief_date}-${i}`}>
                <div className="meta">
                  <Link to={`/brief/${m.brief_date}`}>{fmtDate(m.brief_date)}</Link>
                  <span>{SECTION_LABEL[m.section]}</span>
                  {m.feedback && <span className="pill">{FEEDBACK_LABEL[m.feedback]}</span>}
                </div>
                <Markdown className="small">{m.reason}</Markdown>
              </li>
            ))}
          </ul>
        </section>
      )}

      {p.events.length > 0 && (
        <details className="paper-section history">
          <summary className="section-title">History ({p.events.length})</summary>
          <ul className="events">
            {p.events.map((e, i) => (
              <li key={i}>
                <span className="event-kind">{e.kind}</span>
                {(e.from_value || e.to_value) && (
                  <span className="event-change">
                    {e.from_value ?? "–"} → {e.to_value ?? "–"}
                  </span>
                )}
                <span className="muted">{e.origin}</span>
                <time className="muted" dateTime={e.at} title={fmtDateTime(e.at)}>
                  {relTime(e.at)}
                </time>
              </li>
            ))}
          </ul>
        </details>
      )}

      <DeletePaper paper={p} inDrawer={inDrawer} />
    </article>
  );
}

function AuthorList({ authors }: { authors: string[] }) {
  const [all, setAll] = useState(false);
  if (!authors.length) return null;
  const limit = 10;
  const shown = all ? authors : authors.slice(0, limit);
  return (
    <p className="authors">
      {shown.join(", ")}
      {authors.length > limit && (
        <>
          {" "}
          <button type="button" className="link-btn" onClick={() => setAll(!all)}>
            {all ? "show fewer" : `+${authors.length - limit} more`}
          </button>
        </>
      )}
    </p>
  );
}

/**
 * Markdown notes with an 800 ms debounced autosave (hooks/useAutosave.ts): flushed on blur, when the
 * drawer closes and when the page is hidden; newer notes from another device are picked up, and a
 * clash with unsaved text here is shown instead of being overwritten.
 */
function NotesEditor({ paper }: { paper: PaperDetail }) {
  const qc = useQueryClient();
  const toast = useToast();
  const id = paper.id;
  const notes = useAutosave({
    key: `notes:${id}`,
    serverValue: paper.notes,
    delayMs: 800,
    save: async (value, keepalive) => {
      const updated = await api.patchPaper(id, { notes: value }, keepalive);
      // Take only the notes from the answer: its other fields may predate a concurrent status edit.
      qc.setQueryData<PaperDetail>(qk.paper(id), (old) =>
        old ? { ...old, notes: updated.notes, has_notes: updated.has_notes, events: updated.events } : old,
      );
      patchPaperEverywhere(qc, id, { has_notes: updated.has_notes });
      return updated.notes;
    },
    onError: (err) => toast.error(`Notes not saved (kept on this device): ${err.message}`),
    onStale: () => void qc.invalidateQueries({ queryKey: qk.paper(id) }),
  });
  const text = notes.text;
  const [mode, setMode] = useState<"edit" | "preview">(text ? "preview" : "edit");

  return (
    <section className="paper-section notes" aria-labelledby="notes-h">
      <div className="section-head">
        <h2 id="notes-h" className="section-title">
          Notes
        </h2>
        <span aria-live="polite">
          <SaveIndicator state={notes.state} onRetry={notes.flush} />
        </span>
        <Segmented
          label="Notes view"
          size="sm"
          value={mode}
          options={[
            { value: "edit", label: "Write" },
            { value: "preview", label: "Preview" },
          ]}
          onChange={setMode}
        />
      </div>
      {notes.conflict !== null && (
        <ConflictNotice
          what="These notes"
          theirs={notes.conflict}
          fromDraft={notes.conflictFromDraft}
          onKeepMine={notes.keepMine}
          onLoadTheirs={notes.loadTheirs}
        />
      )}
      {mode === "edit" ? (
        <textarea
          className="notes-input"
          aria-label="Notes (markdown)"
          placeholder="Your notes — markdown and $math$ supported. Saved automatically."
          value={text}
          rows={Math.min(24, Math.max(6, text.split("\n").length + 2))}
          onChange={(e) => notes.change(e.target.value)}
          onBlur={notes.flush}
        />
      ) : text.trim() ? (
        <div className="notes-preview" onDoubleClick={() => setMode("edit")}>
          <Markdown>{text}</Markdown>
        </div>
      ) : (
        <p className="muted">
          No notes yet.{" "}
          <button type="button" className="link-btn" onClick={() => setMode("edit")}>
            Write some
          </button>
        </p>
      )}
    </section>
  );
}

function OverviewSection({ paper }: { paper: PaperDetail }) {
  const qc = useQueryClient();
  const toast = useToast();
  const id = paper.id;
  const [requested, setRequested] = useState(false);
  const [expanded, setExpanded] = useState(false);
  const claudeBlocked = useClaudeBlocked();

  const fetchOverview = async (refresh: boolean) => {
    const o = await api.overview(id, refresh);
    qc.setQueryData<PaperDetail>(qk.paper(id), (old) =>
      old ? { ...old, overview: o.markdown, overview_fetched_at: o.fetched_at } : old,
    );
    return o;
  };

  const overview = useQuery({
    queryKey: qk.overview(id),
    queryFn: () => fetchOverview(false),
    enabled: requested && !paper.overview,
    retry: false,
    staleTime: Infinity,
  });
  const refresh = useMutation({
    mutationFn: () => fetchOverview(true),
    onSuccess: (o) => qc.setQueryData(qk.overview(id), o),
    onError: (err) => toast.error(`Couldn't refresh overview: ${err.message}`),
  });
  const loading = overview.isFetching || refresh.isPending;
  const elapsed = useElapsed(loading);

  const markdown = overview.data?.markdown ?? paper.overview;
  const fetchedAt = overview.data?.fetched_at ?? paper.overview_fetched_at;

  return (
    <section className="paper-section" aria-labelledby="ov-h">
      <div className="section-head">
        <h2 id="ov-h" className="section-title">
          <Icon name="sparkle" size={16} /> AI overview
        </h2>
        {markdown && !loading && !claudeBlocked && (
          <button type="button" className="btn btn-ghost btn-sm" onClick={() => refresh.mutate()}>
            <Icon name="refresh" /> Refresh
          </button>
        )}
      </div>
      {loading ? (
        <div>
          <p className="muted small">
            <Spinner size={12} /> Fetching alphaXiv's report… {elapsed > 0 && `${elapsed}s`}
          </p>
          <SkeletonLines lines={5} />
        </div>
      ) : markdown ? (
        <>
          <div className={`overview${expanded ? " expanded" : ""}`}>
            <Markdown>{markdown}</Markdown>
          </div>
          <div className="overview-foot">
            <button type="button" className="link-btn" onClick={() => setExpanded(!expanded)} aria-expanded={expanded}>
              {expanded ? "Collapse" : "Read full overview"}
            </button>
            {fetchedAt && <span className="muted small">from alphaXiv · {relTime(fetchedAt)}</span>}
          </div>
        </>
      ) : overview.isError ? (
        isNotFound(overview.error) ? (
          <p className="muted">alphaXiv has no AI overview for this paper.</p>
        ) : (
          <ErrorBox error={overview.error} onRetry={() => overview.refetch()} />
        )
      ) : claudeBlocked ? (
        <ConnectClaude state={claudeBlocked} what="AI overviews come from alphaXiv" />
      ) : (
        <button type="button" className="btn" onClick={() => setRequested(true)}>
          <Icon name="sparkle" /> Load AI overview
        </button>
      )}
    </section>
  );
}

function AskSection({ paper }: { paper: PaperDetail }) {
  const qc = useQueryClient();
  const toast = useToast();
  const [question, setQuestion] = useState("");
  const claudeBlocked = useClaudeBlocked();
  const ask = useMutation({
    mutationFn: (q: string) => api.ask(paper.id, q),
    onSuccess: (qa) => {
      qc.setQueryData<PaperDetail>(qk.paper(paper.id), (old) =>
        old ? { ...old, qa: [qa, ...old.qa.filter((x) => x.id !== qa.id)] } : old,
      );
      setQuestion("");
    },
    onError: (err) => toast.error(`Couldn't ask: ${err.message}`),
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    const q = question.trim();
    if (q.length >= 3) ask.mutate(q);
  };

  return (
    <section className="paper-section" aria-labelledby="ask-h">
      <h2 id="ask-h" className="section-title">
        <Icon name="ask" size={16} /> Ask this paper
      </h2>
      {claudeBlocked ? (
        <ConnectClaude state={claudeBlocked} what="Questions are answered from the paper's PDF" />
      ) : (
        <form className="ask-form" onSubmit={submit}>
          <textarea
            aria-label="Question about this paper"
            placeholder="e.g. What do they compare against, and where does the method fall short?"
            rows={2}
            maxLength={2000}
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) submit(e);
            }}
          />
          <button type="submit" className="btn btn-primary" disabled={question.trim().length < 3 || ask.isPending}>
            {ask.isPending ? <Spinner /> : <Icon name="ask" />} Ask
          </button>
        </form>
      )}
      {paper.qa.length > 0 && (
        <ul className="qa-list">
          {paper.qa.map((qa) => (
            <li key={qa.id} className="qa">
              <p className="qa-q">
                <strong>{qa.question}</strong> <span className="muted small">{relTime(qa.created_at)}</span>
              </p>
              {qa.status === "running" ? (
                <RunningAnswer qa={qa} onRecheck={() => void qc.invalidateQueries({ queryKey: qk.paper(paper.id) })} />
              ) : qa.status === "failed" ? (
                <p className="error-text small">Failed: {qa.error ?? "unknown error"}</p>
              ) : (
                <Markdown className="qa-a">{qa.answer_md}</Markdown>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/**
 * A question still being answered. Polling stops once it is older than QA_STALE_MS (its job most likely
 * died with a server restart); it is then shown as stalled instead of spinning forever.
 */
function RunningAnswer({ qa, onRecheck }: { qa: PaperQA; onRecheck: () => void }) {
  const now = useNow(15_000);
  if (isQaStale(qa, now)) {
    return (
      <p className="error-text small">
        Still no answer after {Math.round(QA_STALE_MS / 60_000)}+ minutes: the server may have restarted while
        answering. Ask again, or{" "}
        <button type="button" className="link-btn" onClick={onRecheck}>
          check again
        </button>
        .
      </p>
    );
  }
  return (
    <p className="muted small">
      <Spinner size={12} /> Reading the paper… this can take a minute.
    </p>
  );
}

function DeletePaper({ paper, inDrawer }: { paper: PaperDetail; inDrawer: boolean }) {
  const qc = useQueryClient();
  const toast = useToast();
  const navigate = useNavigate();
  const { closePaper } = usePaperNav();
  const del = useMutation({
    mutationFn: () => api.deletePaper(paper.id),
    onSuccess: () => {
      toast.success("Removed from the local library");
      qc.removeQueries({ queryKey: qk.paper(paper.id) });
      qc.invalidateQueries({ queryKey: ["papers"] });
      qc.invalidateQueries({ queryKey: qk.status });
      if (inDrawer) closePaper();
      else navigate("/library");
    },
    onError: (err) => toast.error(`Couldn't remove: ${err.message}`),
  });
  return (
    <div className="danger-zone">
      <button
        type="button"
        className="btn btn-ghost btn-sm btn-danger"
        disabled={del.isPending}
        onClick={() => {
          if (window.confirm("Remove this paper from the local library? alphaXiv is not touched.")) del.mutate();
        }}
      >
        <Icon name="trash" /> Remove from library
      </button>
    </div>
  );
}
