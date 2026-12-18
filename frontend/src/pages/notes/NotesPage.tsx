import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useCreateNote, useDocumentsInfinite, useProjects, useSources } from "../../api/queries";
import type { DocumentKind } from "../../api/types";
import { DocumentRow } from "../../components/DocBits";
import { Icon, Spinner } from "../../components/Icon";
import { EmptyState, ErrorBox, SkeletonCards } from "../../components/ui";
import { DOC_KIND_FILTERS, DOC_KIND_LABEL, pluralize } from "../../lib/format";
import { isTypingTarget, useDebounced } from "../../lib/hooks";

const isKind = (v: string | null): v is DocumentKind => !!v && v in DOC_KIND_LABEL;
const toId = (v: string | null) => (v && /^\d+$/.test(v) ? Number(v) : undefined);

/** /notes — notes written here and documents synced from Drive, git and Zotero. */
export function NotesPage() {
  const [params, setParams] = useSearchParams();
  const projects = useProjects();
  const sources = useSources();
  const create = useCreateNote();

  const q = (params.get("q") ?? "").trim();
  const kindParam = params.get("kind");
  const kind = isKind(kindParam) ? kindParam : undefined;
  const project = toId(params.get("project"));
  const source = toId(params.get("source"));
  const sourceName = source != null ? sources.data?.find((s) => s.id === source)?.name : undefined;

  const setParam = (key: string, value: string | null) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (value === null || value === "") next.delete(key);
        else next.set(key, value);
        return next;
      },
      { replace: true },
    );

  // Search box: local state, debounced into the URL.
  const [qInput, setQInput] = useState(q);
  const debouncedQ = useDebounced(qInput.trim(), 250);
  const typed = useRef(false);
  useEffect(() => {
    if (!typed.current || debouncedQ !== qInput.trim()) return;
    typed.current = false;
    if (debouncedQ !== q) setParam("q", debouncedQ || null);
  }, [debouncedQ]);
  useEffect(() => {
    if (q !== qInput.trim()) {
      typed.current = false;
      setQInput(q);
    }
  }, [q]);

  const searchRef = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "/" || e.metaKey || e.ctrlKey || e.altKey || isTypingTarget(e.target)) return;
      e.preventDefault();
      searchRef.current?.focus();
      searchRef.current?.select();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const query = useMemo(() => ({ q: q || undefined, kind, project, source }), [q, kind, project, source]);
  const list = useDocumentsInfinite(query);
  const { hasNextPage, isFetchingNextPage, fetchNextPage } = list;
  const items = useMemo(() => list.data?.pages.flatMap((p) => p.items) ?? [], [list.data]);
  const total = list.data?.pages[0]?.total ?? 0;
  const filtered = !!(q || kind || project != null || source != null);

  // Infinite scroll.
  const sentinel = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = sentinel.current;
    if (!el || !hasNextPage || isFetchingNextPage) return;
    const io = new IntersectionObserver((entries) => entries.some((e) => e.isIntersecting) && fetchNextPage(), {
      rootMargin: "400px",
    });
    io.observe(el);
    return () => io.disconnect();
  }, [hasNextPage, isFetchingNextPage, fetchNextPage]);

  const newNote = () => create.mutate({ title: "Untitled note", project_id: project ?? null });

  return (
    <div className="page page-wide">
      <header className="page-head">
        <div>
          <h1 className="page-title">Notes</h1>
          <p className="muted">Notes written here, and documents synced from Google Drive, git (Overleaf, GitHub) and Zotero.</p>
        </div>
        <div className="page-actions">
          <Link to="/settings#sources" className="btn btn-sm btn-ghost">
            <Icon name="link" /> Sources
          </Link>
          <button type="button" className="btn btn-sm btn-primary" onClick={newNote} disabled={create.isPending}>
            {create.isPending ? <Spinner /> : <Icon name="plus" />} New note
          </button>
        </div>
      </header>

      <div className="search-bar">
        <div className="search-input">
          <Icon name="search" />
          <input
            ref={searchRef}
            type="search"
            placeholder="Search titles and text…  ( / )"
            aria-label="Search notes and documents"
            value={qInput}
            onChange={(e) => {
              typed.current = true;
              setQInput(e.target.value);
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter") setParam("q", qInput.trim() || null);
            }}
          />
          {list.isFetching && !list.isFetchingNextPage && <Spinner size={14} label="Searching" />}
        </div>
      </div>

      <div className="filters notes-filters">
        <div className="filter-chips" role="group" aria-label="Kind">
          <button type="button" className="chip-toggle" aria-pressed={!kind} onClick={() => setParam("kind", null)}>
            All
          </button>
          {DOC_KIND_FILTERS.map((f) => (
            <button
              key={f.kind}
              type="button"
              className={`chip-toggle kind-${f.kind}`}
              aria-pressed={kind === f.kind}
              onClick={() => setParam("kind", kind === f.kind ? null : f.kind)}
            >
              {f.label}
            </button>
          ))}
        </div>
        <select aria-label="Project" value={project ?? ""} onChange={(e) => setParam("project", e.target.value || null)}>
          <option value="">All projects</option>
          {(projects.data ?? [])
            .filter((pr) => pr.status !== "archived" || pr.id === project)
            .map((pr) => (
              <option key={pr.id} value={pr.id}>
                {pr.name}
              </option>
            ))}
        </select>
        {source != null && (
          <span className="chip chip-removable">
            Source: {sourceName ?? `#${source}`}
            <button type="button" aria-label="Show documents from all sources" onClick={() => setParam("source", null)}>
              <Icon name="x" size={12} />
            </button>
          </span>
        )}
      </div>

      <div className="result-head">
        <span className="muted small" aria-live="polite">
          {list.isLoading ? "Loading…" : pluralize(total, "document")}
          {q && (
            <>
              {" "}
              ·{" "}
              <Link to={`/search?q=${encodeURIComponent(q)}`}>search papers and full texts too</Link>
            </>
          )}
        </span>
      </div>

      {list.isLoading ? (
        <SkeletonCards count={4} />
      ) : list.isError ? (
        <ErrorBox error={list.error} onRetry={() => list.refetch()} />
      ) : items.length === 0 ? (
        filtered ? (
          <EmptyState icon={q ? "search" : "note"} title={q ? "No matches" : "Nothing here"}>
            <p>
              {q
                ? "No notes or documents match. Try other words, or clear the filters."
                : `No ${kind ? DOC_KIND_FILTERS.find((f) => f.kind === kind)?.label.toLowerCase() : "documents"} ${project != null ? "in this project" : "for this filter"} yet.`}
            </p>
            <button type="button" className="btn" onClick={() => setParams(new URLSearchParams(), { replace: true })}>
              Clear filters
            </button>
          </EmptyState>
        ) : (
          <EmptyState icon="note" title="No notes yet">
            <p>
              Write notes here — about a paper, a project or an idea. To see your manuscripts too, add a Google Drive folder
              or a git repository (Overleaf, GitHub) under <Link to="/settings#sources">Settings → Sources</Link>.
            </p>
            <button type="button" className="btn btn-primary" onClick={newNote} disabled={create.isPending}>
              <Icon name="plus" /> New note
            </button>
          </EmptyState>
        )
      ) : (
        <ul className={`paper-list${list.isPlaceholderData ? " is-stale" : ""}`}>
          {items.map((d) => (
            <DocumentRow key={d.id} doc={d} showProject={project == null} />
          ))}
        </ul>
      )}

      <div ref={sentinel} />
      {list.hasNextPage && (
        <div className="load-more">
          <button type="button" className="btn" disabled={list.isFetchingNextPage} onClick={() => list.fetchNextPage()}>
            {list.isFetchingNextPage ? <Spinner /> : null} Load more ({total - items.length} left)
          </button>
        </div>
      )}
    </div>
  );
}
