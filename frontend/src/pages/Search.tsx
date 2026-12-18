import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { usePassagesInfinite, usePatchPaper, useSearchAll } from "../api/queries";
import type { Passage, SearchHit } from "../api/types";
import { DocKindBadge, DocumentRow, notePath } from "../components/DocBits";
import { Icon, Spinner } from "../components/Icon";
import { PaperLink, usePaperNav } from "../components/PaperNav";
import { Snippet } from "../components/Snippet";
import { EmptyState, ErrorBox, SkeletonCards, StatusSelect } from "../components/ui";
import { authorsShort, fmtDate, truncate } from "../lib/format";
import { isTypingTarget, useDebounced } from "../lib/hooks";

/**
 * /search?q= — one box over everything: library papers (titles, abstracts, notes, highlights), passages
 * of papers' full texts and of documents (with page numbers), and notes / synced documents.
 */
export function SearchPage() {
  const [params, setParams] = useSearchParams();
  const { drawerOpen } = usePaperNav();
  const q = (params.get("q") ?? "").trim();

  const setQ = (value: string) =>
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (value) next.set("q", value);
        else next.delete("q");
        return next;
      },
      { replace: true },
    );

  // Same pattern as the library: local box, debounced into the URL, never while the paper drawer is
  // open (a search-param navigation from this background page would close it).
  const [input, setInput] = useState(q);
  const debounced = useDebounced(input.trim(), 300);
  const typed = useRef(false);
  useEffect(() => {
    if (!typed.current || drawerOpen || debounced !== input.trim()) return;
    typed.current = false;
    if (debounced !== q) setQ(debounced);
  }, [debounced, drawerOpen]);
  useEffect(() => {
    if (q !== input.trim()) {
      typed.current = false;
      setInput(q);
    }
  }, [q]);

  const box = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "/" || drawerOpen || e.metaKey || e.ctrlKey || e.altKey || isTypingTarget(e.target)) return;
      e.preventDefault();
      box.current?.focus();
      box.current?.select();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [drawerOpen]);

  const res = useSearchAll(q);
  const data = q ? res.data : undefined;
  const empty = !!data && !data.papers.length && !data.passages.length && !data.documents.length;

  return (
    <div className="page page-narrow search-page">
      <header className="page-head">
        <div>
          <h1 className="page-title">Search</h1>
          <p className="muted">Papers, their full texts, your highlights, notes and documents — in one place.</p>
        </div>
      </header>

      <form
        className="search-bar"
        role="search"
        onSubmit={(e) => {
          e.preventDefault();
          typed.current = false;
          setQ(input.trim());
        }}
      >
        <div className="search-input">
          <Icon name="search" />
          <input
            ref={box}
            type="search"
            autoFocus={!q}
            aria-label="Search everything"
            placeholder="Search papers, passages, notes…  ( / )"
            value={input}
            onChange={(e) => {
              typed.current = true;
              setInput(e.target.value);
            }}
          />
          {res.isFetching && <Spinner size={14} label="Searching" />}
        </div>
      </form>

      {!q ? (
        <EmptyState icon="search" title="Search everything">
          <p>
            Finds papers in your library (titles, abstracts, your notes and highlights), passages in their full text
            with the page they're on, and your notes and synced documents (Google Docs, Overleaf, GitHub).
          </p>
        </EmptyState>
      ) : res.isLoading ? (
        <SkeletonCards count={3} />
      ) : res.isError && !data ? (
        <ErrorBox error={res.error} onRetry={() => res.refetch()} />
      ) : empty ? (
        <EmptyState icon="search" title="No matches">
          <p>Nothing matches “{q}”. Try other words, or fewer of them.</p>
        </EmptyState>
      ) : data ? (
        <div className={res.isPlaceholderData ? "is-stale search-results" : "search-results"}>
          {res.isError && <ErrorBox error={res.error} onRetry={() => res.refetch()} />}
          {data.papers.length > 0 && <PapersGroup q={q} items={data.papers} />}
          {data.passages.length > 0 && <PassagesGroup key={q} q={q} items={data.passages} />}
          {data.documents.length > 0 && (
            <section className="search-group" aria-labelledby="sr-docs">
              <div className="section-head">
                <h2 id="sr-docs" className="section-title">
                  Notes &amp; documents <span className="count">{data.documents.length}</span>
                </h2>
                <Link to={`/notes?q=${encodeURIComponent(q)}`} className="small search-more">
                  All in Notes →
                </Link>
              </div>
              <ul className="paper-list">
                {data.documents.map((d) => (
                  <DocumentRow key={d.id} doc={d} />
                ))}
              </ul>
            </section>
          )}
        </div>
      ) : null}
    </div>
  );
}

function PapersGroup({ q, items }: { q: string; items: SearchHit[] }) {
  const patch = usePatchPaper();
  return (
    <section className="search-group" aria-labelledby="sr-papers">
      <div className="section-head">
        <h2 id="sr-papers" className="section-title">
          Papers <span className="count">{items.length}</span>
        </h2>
        <Link to={`/library?q=${encodeURIComponent(q)}&status=all`} className="small search-more">
          All in Library →
        </Link>
      </div>
      <ul className="paper-list">
        {items.map((hit) => (
          <li key={hit.id} className="paper-row">
            <div className="paper-row-main">
              <div className="paper-row-top">
                <h3 className="paper-title">
                  <PaperLink id={hit.id}>{hit.title}</PaperLink>
                </h3>
                <StatusSelect
                  value={hit.status}
                  label={`Status of ${hit.title}`}
                  onChange={(status) => patch.mutate({ id: hit.id, patch: { status } })}
                />
              </div>
              <div className="meta">
                {hit.authors.length > 0 && <span className="meta-authors">{authorsShort(hit.authors)}</span>}
                {hit.venue && <span className="venue">{hit.venue}</span>}
                {hit.published_date && <span>{fmtDate(hit.published_date)}</span>}
              </div>
              {hit.snippet && <Snippet html={hit.snippet} />}
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** Passages from /api/search; "Show more" switches to paged GET /api/passages. */
function PassagesGroup({ q, items }: { q: string; items: Passage[] }) {
  const [more, setMore] = useState(false);
  const paged = usePassagesInfinite({ q }, more);
  const pagedItems = useMemo(() => paged.data?.pages.flatMap((p) => p.items) ?? [], [paged.data]);
  const total = paged.data?.pages[0]?.total;
  const shown = more && paged.data ? pagedItems : items;

  return (
    <section className="search-group" aria-labelledby="sr-passages">
      <div className="section-head">
        <h2 id="sr-passages" className="section-title">
          Passages <span className="count">{more && total != null ? total : items.length}</span>
        </h2>
      </div>
      <ul className="passage-list">
        {shown.map((p) => (
          <PassageItem key={p.chunk_id} p={p} />
        ))}
      </ul>
      {more && paged.isError && <ErrorBox error={paged.error} onRetry={() => paged.refetch()} />}
      <div className="load-more">
        {!more ? (
          <button type="button" className="btn btn-sm" onClick={() => setMore(true)}>
            Show more passages
          </button>
        ) : paged.isLoading ? (
          <Spinner label="Loading passages" />
        ) : paged.hasNextPage ? (
          <button type="button" className="btn btn-sm" disabled={paged.isFetchingNextPage} onClick={() => void paged.fetchNextPage()}>
            {paged.isFetchingNextPage ? <Spinner /> : null} Load more ({(total ?? 0) - pagedItems.length} left)
          </button>
        ) : null}
      </div>
    </section>
  );
}

function PassageItem({ p }: { p: Passage }) {
  return (
    <li className="passage">
      <div className="passage-head">
        {p.paper ? (
          <PaperLink id={p.paper.id} page={p.page} className="paper-title-sm">
            {p.paper.title}
          </PaperLink>
        ) : p.document ? (
          <Link to={notePath(p.document.id)} className="paper-title-sm">
            {p.document.title}
          </Link>
        ) : (
          <span className="muted">(source removed)</span>
        )}
        {p.paper && p.page != null && (
          <PaperLink id={p.paper.id} page={p.page} className="pill passage-page">
            <span className="sr-only">Open the full text at </span>p. {p.page}
          </PaperLink>
        )}
        {p.document && <DocKindBadge kind={p.document.kind} />}
      </div>
      {p.paper && p.paper.authors.length > 0 && <p className="muted small passage-by">{authorsShort(p.paper.authors, 2)}</p>}
      {p.snippet ? (
        <Snippet html={p.snippet} className="snippet passage-text" />
      ) : (
        <p className="snippet passage-text">{truncate(p.text, 360)}</p>
      )}
    </li>
  );
}
