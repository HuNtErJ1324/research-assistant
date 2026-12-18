import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, type PaperQuery } from "../api/client";
import { qk, storePaper, useFolders, usePapersInfinite, usePatchPaper, useProjects, useTags } from "../api/queries";
import type { PaperStatus, SearchHit, SearchMode, SortKey } from "../api/types";
import { AddToProjectMenu } from "../components/AddToProject";
import { Icon, Spinner } from "../components/Icon";
import { PaperLink, usePaperNav } from "../components/PaperNav";
import { Snippet } from "../components/Snippet";
import { useToast } from "../components/Toast";
import { EmptyState, ErrorBox, PriorityBadge, Segmented, SkeletonCards, StatusSelect } from "../components/ui";
import { authorsShort, fmtDate, PRIORITY_LABEL, STATUS_KEYS, STATUS_LABEL, STATUS_MENU } from "../lib/format";
import { isTypingTarget, useDebounced, useLatest } from "../lib/hooks";

type TabKey = PaperStatus | "all";
const TABS: { key: TabKey; label: string }[] = [
  { key: "inbox", label: "Inbox" },
  { key: "to_read", label: "To read" },
  { key: "reading", label: "Reading" },
  { key: "done", label: "Done" },
  { key: "archived", label: "Archived" },
  { key: "all", label: "All" },
];
const DEFAULT_TAB: TabKey = "to_read";

const SORTS: { value: SortKey; label: string }[] = [
  { value: "relevance", label: "Relevance" },
  { value: "added", label: "Date added" },
  { value: "published", label: "Published" },
  { value: "priority", label: "Priority" },
  { value: "status_changed", label: "Status changed" },
  { value: "title", label: "Title" },
];

const MODES: { value: SearchMode; label: string; title: string }[] = [
  { value: "hybrid", label: "Hybrid", title: "Keywords + meaning (recommended)" },
  { value: "keyword", label: "Keyword", title: "Exact words only" },
  { value: "semantic", label: "Semantic", title: "Meaning only (embeddings)" },
];

export function LibraryPage() {
  const [params, setParams] = useSearchParams();
  const { drawerOpen, openPaper } = usePaperNav();
  const toast = useToast();
  const qc = useQueryClient();
  const patch = usePatchPaper();
  const folders = useFolders();
  const tags = useTags();
  const projects = useProjects();

  const tab = (params.get("status") as TabKey | null) ?? DEFAULT_TAB;
  const q = params.get("q") ?? "";
  const mode = (params.get("mode") as SearchMode | null) ?? "hybrid";
  const folder = params.get("folder") ?? "";
  const tag = params.get("tag") ?? "";
  const projectParam = params.get("project") ?? "";
  const project = /^\d+$/.test(projectParam) ? Number(projectParam) : undefined;
  const sortParam = params.get("sort") as SortKey | null;
  const sort: SortKey = sortParam && (sortParam !== "relevance" || q) ? sortParam : q ? "relevance" : "added";
  const order = (params.get("order") as "asc" | "desc" | null) ?? (sort === "title" ? "asc" : "desc");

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

  // Search box: local state, debounced into the URL. Only what the user typed is pushed,
  // once it has settled, and never while the paper drawer is open (a search-param
  // navigation from this background page would replace the /paper route and close it).
  const [qInput, setQInput] = useState(q);
  const debouncedQ = useDebounced(qInput.trim(), 250);
  const typed = useRef(false);
  useEffect(() => {
    if (!typed.current || drawerOpen || debouncedQ !== qInput.trim()) return;
    typed.current = false;
    if (debouncedQ !== q) setParam("q", debouncedQ || null);
  }, [debouncedQ, drawerOpen]);
  useEffect(() => {
    // URL changed elsewhere (back/forward): reflect it in the box.
    if (q !== qInput.trim()) {
      typed.current = false;
      setQInput(q);
    }
  }, [q]);

  const query: PaperQuery = useMemo(
    () => ({
      q: q || undefined,
      status: tab === "all" ? "all" : [tab],
      folder: folder || undefined,
      tag: tag || undefined,
      project,
      mode: q ? mode : undefined,
      sort,
      order,
    }),
    [q, tab, folder, tag, project, mode, sort, order],
  );
  const list = usePapersInfinite(query);
  const { hasNextPage, isFetchingNextPage, fetchNextPage } = list;
  const items = useMemo(() => list.data?.pages.flatMap((p) => p.items) ?? [], [list.data]);
  const total = list.data?.pages[0]?.total ?? 0;

  // Selection + keyboard cursor.
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [active, setActive] = useState(-1);
  const queryKey = JSON.stringify(query);
  useEffect(() => {
    setSelected(new Set());
    setActive(-1);
  }, [queryKey]);

  const toggleSelect = (id: string) =>
    setSelected((s) => {
      const n = new Set(s);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });

  const bulk = useMutation({
    mutationFn: api.bulk,
    onSuccess: (r) => {
      toast.success(`Updated ${r.updated} paper${r.updated === 1 ? "" : "s"}`);
      setSelected(new Set());
      qc.invalidateQueries({ queryKey: ["papers"] });
      qc.invalidateQueries({ queryKey: ["paper"], refetchType: "none" });
      qc.invalidateQueries({ queryKey: qk.tags });
      qc.invalidateQueries({ queryKey: qk.status });
    },
    onError: (err) => toast.error(`Bulk update failed: ${err.message}`),
  });

  const searchRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLUListElement>(null);
  /** Keyboard status change: the selection (via bulk, which clears it) or else the cursor row. */
  const setStatus = (status: PaperStatus) => {
    if (selected.size) bulk.mutate({ ids: [...selected], patch: { status } });
    else if (items[active]) patch.mutate({ id: items[active].id, patch: { status } });
  };
  const state = useLatest({ items, active, selected, drawerOpen, setStatus });

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const s = state.current;
      if (s.drawerOpen || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "/" && !isTypingTarget(e.target)) {
        e.preventDefault();
        searchRef.current?.focus();
        searchRef.current?.select();
        return;
      }
      if (isTypingTarget(e.target)) return;
      const n = s.items.length;
      const cur = s.items[s.active];
      switch (e.key) {
        case "j":
          if (n) setActive(Math.min(s.active + 1, n - 1));
          break;
        case "k":
          if (n) setActive(Math.max(s.active - 1, 0));
          break;
        case "Enter": {
          const t = e.target as HTMLElement;
          if (cur && !t.closest("a, button, select, input")) openPaper(cur.id);
          else return;
          break;
        }
        case "x":
          if (cur) toggleSelect(cur.id);
          break;
        case "Escape":
          if (s.selected.size) setSelected(new Set());
          else return;
          break;
        case "1":
        case "2":
        case "3":
        case "4":
        case "5": {
          if (!s.selected.size && !cur) return;
          s.setStatus(STATUS_KEYS[Number(e.key) - 1]);
          break;
        }
        default:
          return;
      }
      e.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [openPaper]);

  useEffect(() => {
    if (active < 0) return;
    const el = listRef.current?.querySelector<HTMLElement>(`[data-index="${active}"]`);
    el?.scrollIntoView({ block: "nearest" });
    if (active >= items.length - 5 && hasNextPage && !isFetchingNextPage) fetchNextPage();
  }, [active]);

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

  const [showAdd, setShowAdd] = useState(false);
  const allLoadedSelected = items.length > 0 && items.every((i) => selected.has(i.id));

  return (
    <div className="page page-wide">
      <header className="page-head">
        <div>
          <h1 className="page-title">Library</h1>
        </div>
        <div className="page-actions">
          <Link to="/import" className="btn btn-sm btn-ghost">
            <Icon name="import" /> Import
          </Link>
          <button type="button" className="btn btn-sm" onClick={() => setShowAdd((v) => !v)} aria-expanded={showAdd}>
            <Icon name="plus" /> Add paper
          </button>
        </div>
      </header>

      {showAdd && <AddPaperForm onDone={() => setShowAdd(false)} />}

      <div className="search-bar">
        <div className="search-input">
          <Icon name="search" />
          <input
            ref={searchRef}
            type="search"
            placeholder="Search titles, abstracts, notes…  ( / )"
            aria-label="Search library"
            value={qInput}
            onChange={(e) => {
              typed.current = true;
              setQInput(e.target.value);
            }}
            onKeyDown={(e) => {
              if (e.key === "Escape") {
                // Leave the box for j/k navigation but keep the query (browsers clear type=search on Esc).
                e.preventDefault();
                e.currentTarget.blur();
              }
              if (e.key === "Enter") setParam("q", qInput.trim() || null);
            }}
          />
          {list.isFetching && !list.isFetchingNextPage && <Spinner size={14} label="Searching" />}
        </div>
        <Segmented label="Search mode" size="sm" value={mode} options={MODES} onChange={(m) => setParam("mode", m === "hybrid" ? null : m)} />
      </div>

      <div className="tabs" role="tablist" aria-label="Status">
        {TABS.map((t) => (
          <button
            key={t.key}
            type="button"
            role="tab"
            aria-selected={tab === t.key}
            className={tab === t.key ? "active" : ""}
            onClick={() => setParam("status", t.key === DEFAULT_TAB ? null : t.key)}
          >
            {t.label}
          </button>
        ))}
      </div>

      <div className="filters">
        <select aria-label="Folder" value={folder} onChange={(e) => setParam("folder", e.target.value || null)}>
          <option value="">All folders</option>
          {(folders.data ?? []).map((f) => (
            <option key={f.folder_id} value={f.folder_id}>
              {f.name} ({f.paper_count})
            </option>
          ))}
        </select>
        <select
          aria-label="Project"
          value={projectParam}
          onChange={(e) => {
            const value = e.target.value;
            setParams(
              (prev) => {
                const next = new URLSearchParams(prev);
                if (value) {
                  next.set("project", value);
                  // A project's papers span every reading status: show them all unless a tab was chosen.
                  if (!prev.has("status")) next.set("status", "all");
                } else next.delete("project");
                return next;
              },
              { replace: true },
            );
          }}
        >
          <option value="">All projects</option>
          {(projects.data ?? [])
            .filter((pr) => pr.status !== "archived" || String(pr.id) === projectParam)
            .map((pr) => (
              <option key={pr.id} value={pr.id}>
                {pr.name} ({pr.paper_count})
              </option>
            ))}
        </select>
        <select aria-label="Tag" value={tag} onChange={(e) => setParam("tag", e.target.value || null)}>
          <option value="">All tags</option>
          {(tags.data ?? []).map((t) => (
            <option key={t.tag} value={t.tag}>
              {t.tag} ({t.count})
            </option>
          ))}
        </select>
        <div className="sort">
          <select aria-label="Sort by" value={sort} onChange={(e) => setParam("sort", e.target.value)}>
            {SORTS.filter((s) => s.value !== "relevance" || q).map((s) => (
              <option key={s.value} value={s.value}>
                {s.label}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="icon-btn"
            aria-label={order === "desc" ? "Descending (click for ascending)" : "Ascending (click for descending)"}
            title={order === "desc" ? "Descending" : "Ascending"}
            onClick={() => setParam("order", order === "desc" ? "asc" : "desc")}
          >
            <Icon name="arrowUp" className={order === "desc" ? "flip" : ""} />
          </button>
        </div>
      </div>

      <div className="result-head">
        <label className="check" title="Select all loaded">
          <input
            type="checkbox"
            checked={allLoadedSelected}
            onChange={() => setSelected(allLoadedSelected ? new Set() : new Set(items.map((i) => i.id)))}
            aria-label="Select all loaded papers"
          />
        </label>
        <span className="muted small" aria-live="polite">
          {list.isLoading ? "Loading…" : `${total} paper${total === 1 ? "" : "s"}`}
          {q && tab !== "all" && (
            <>
              {" "}
              in {TABS.find((t) => t.key === tab)?.label} ·{" "}
              <button type="button" className="link-btn" onClick={() => setParam("status", "all")}>
                search all statuses
              </button>
            </>
          )}
          {q && (
            <>
              {" "}
              · <Link to={`/search?q=${encodeURIComponent(q)}`}>search full texts and notes too</Link>
            </>
          )}
        </span>
        <span className="kbd-hint muted small" aria-hidden="true">
          <kbd>j</kbd>/<kbd>k</kbd> move · <kbd>Enter</kbd> open · <kbd>x</kbd> select · <kbd>1</kbd>–<kbd>5</kbd> to
          read/reading/done/archived/inbox
        </span>
      </div>

      {selected.size > 0 && (
        <BulkBar
          ids={[...selected]}
          count={selected.size}
          busy={bulk.isPending}
          tagSuggestions={(tags.data ?? []).map((t) => t.tag)}
          onApply={(p) => bulk.mutate({ ids: [...selected], ...p })}
          onClear={() => setSelected(new Set())}
        />
      )}

      {list.isLoading ? (
        <SkeletonCards count={5} />
      ) : list.isError ? (
        <ErrorBox error={list.error} onRetry={() => list.refetch()} />
      ) : items.length === 0 ? (
        <EmptyState icon={q ? "search" : "library"} title={q ? "No matches" : `Nothing in ${TABS.find((t) => t.key === tab)?.label}`}>
          {project != null && !q ? (
            <p>
              No papers from this project here.{" "}
              <Link to={`/projects/${project}`}>Open the project</Link> to add some, or{" "}
              <button type="button" className="link-btn" onClick={() => setParam("project", null)}>
                show all projects
              </button>
              .
            </p>
          ) : q ? (
            <p>Try different words, another search mode, or all statuses.</p>
          ) : tab === "inbox" ? (
            <p>Papers suggested by briefs and discovery land here until you save or dismiss them.</p>
          ) : (
            <p>
              Add a paper above, <Link to="/import">import a list</Link>, or <Link to="/discover">discover</Link> new
              work.
            </p>
          )}
        </EmptyState>
      ) : (
        <ul ref={listRef} className={`paper-list${list.isPlaceholderData ? " is-stale" : ""}`}>
          {items.map((hit, i) => (
            <LibraryRow
              key={hit.id}
              hit={hit}
              index={i}
              active={i === active}
              selected={selected.has(hit.id)}
              onToggle={() => toggleSelect(hit.id)}
              onFocusRow={() => setActive(i)}
              onStatus={(s) => patch.mutate({ id: hit.id, patch: { status: s } })}
            />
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

function LibraryRow({
  hit,
  index,
  active,
  selected,
  onToggle,
  onFocusRow,
  onStatus,
}: {
  hit: SearchHit;
  index: number;
  active: boolean;
  selected: boolean;
  onToggle: () => void;
  onFocusRow: () => void;
  onStatus: (s: PaperStatus) => void;
}) {
  return (
    <li
      className={`paper-row${active ? " active" : ""}${selected ? " selected" : ""}`}
      data-index={index}
      onClick={onFocusRow}
      aria-current={active ? "true" : undefined}
    >
      <label className="check">
        <input type="checkbox" checked={selected} onChange={onToggle} aria-label={`Select ${hit.title}`} />
      </label>
      <div className="paper-row-main">
        <div className="paper-row-top">
          <h3 className="paper-title">
            <PaperLink id={hit.id}>{hit.title}</PaperLink>
          </h3>
          <StatusSelect value={hit.status} onChange={onStatus} label={`Status of ${hit.title}`} />
        </div>
        <div className="meta">
          {hit.authors.length > 0 && <span className="meta-authors">{authorsShort(hit.authors)}</span>}
          {hit.venue && <span className="venue">{hit.venue}</span>}
          {hit.published_date && <span>{fmtDate(hit.published_date)}</span>}
          <PriorityBadge priority={hit.priority} />
          {hit.rating ? (
            <span title={`Rated ${hit.rating}/5`}>
              <Icon name="star" filled size={13} /> {hit.rating}
            </span>
          ) : null}
          {hit.has_notes && (
            <span title="Has notes">
              <Icon name="edit" size={13} />
              <span className="sr-only">Has notes</span>
            </span>
          )}
        </div>
        {(hit.folders.length > 0 || hit.tags.length > 0) && (
          <div className="chips">
            {hit.folders
              .filter((f) => !f.type.startsWith("default-"))
              .map((f) => (
                <span key={f.folder_id} className="chip chip-folder">
                  {f.name}
                </span>
              ))}
            {hit.tags.map((t) => (
              <span key={t} className="chip">
                #{t}
              </span>
            ))}
          </div>
        )}
        {hit.snippet && <Snippet html={hit.snippet} />}
      </div>
    </li>
  );
}

function BulkBar({
  ids,
  count,
  busy,
  tagSuggestions,
  onApply,
  onClear,
}: {
  ids: string[];
  count: number;
  busy: boolean;
  tagSuggestions: string[];
  onApply: (p: { patch: { status?: PaperStatus; priority?: number }; add_tags?: string[]; remove_tags?: string[] }) => void;
  onClear: () => void;
}) {
  const [tagText, setTagText] = useState("");
  const tagValue = tagText.trim().toLowerCase();
  return (
    <div className="bulk-bar" role="toolbar" aria-label={`${count} selected`}>
      <strong>{count} selected</strong>
      <select
        aria-label="Set status"
        value=""
        disabled={busy}
        onChange={(e) => e.target.value && onApply({ patch: { status: e.target.value as PaperStatus } })}
      >
        <option value="">Status…</option>
        {STATUS_MENU.map((s) => (
          <option key={s} value={s}>
            {STATUS_LABEL[s]}
          </option>
        ))}
      </select>
      <select
        aria-label="Set priority"
        value=""
        disabled={busy}
        onChange={(e) => e.target.value !== "" && onApply({ patch: { priority: Number(e.target.value) } })}
      >
        <option value="">Priority…</option>
        {PRIORITY_LABEL.map((l, i) => (
          <option key={l} value={i}>
            {l}
          </option>
        ))}
      </select>
      <span className="bulk-tags">
        <input
          aria-label="Tag"
          placeholder="tag"
          list="bulk-tag-list"
          value={tagText}
          onChange={(e) => setTagText(e.target.value)}
        />
        <datalist id="bulk-tag-list">
          {tagSuggestions.map((t) => (
            <option key={t} value={t} />
          ))}
        </datalist>
        <button
          type="button"
          className="btn btn-sm"
          disabled={!tagValue || busy}
          onClick={() => {
            onApply({ patch: {}, add_tags: [tagValue] });
            setTagText("");
          }}
        >
          + Tag
        </button>
        <button
          type="button"
          className="btn btn-sm"
          disabled={!tagValue || busy}
          onClick={() => {
            onApply({ patch: {}, remove_tags: [tagValue] });
            setTagText("");
          }}
        >
          − Tag
        </button>
      </span>
      <AddToProjectMenu paperIds={ids} disabled={busy} />
      {busy && <Spinner />}
      <span className="spacer" />
      <button type="button" className="btn btn-sm btn-ghost" onClick={onClear}>
        Clear
      </button>
    </div>
  );
}

function AddPaperForm({ onDone }: { onDone: () => void }) {
  const [ref, setRef] = useState("");
  const [status, setStatus] = useState<PaperStatus>("to_read");
  const toast = useToast();
  const qc = useQueryClient();
  const { openPaper } = usePaperNav();
  const add = useMutation({
    mutationFn: () => api.addPaper({ ref: ref.trim(), status }),
    onSuccess: ({ paper, created }) => {
      storePaper(qc, paper);
      qc.invalidateQueries({ queryKey: ["papers"] });
      qc.invalidateQueries({ queryKey: qk.status });
      toast.success(created ? `Added “${paper.title}”` : `Already in your library: “${paper.title}”`);
      setRef("");
      onDone();
      openPaper(paper.id);
    },
    onError: (err) => toast.error(`Couldn't add: ${err.message}`),
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (ref.trim()) add.mutate();
  };
  return (
    <form className="card add-form" onSubmit={submit}>
      <label className="field grow">
        <span>arXiv id, arXiv/alphaXiv URL, or title</span>
        <input autoFocus value={ref} onChange={(e) => setRef(e.target.value)} placeholder="2501.12948" />
      </label>
      <label className="field">
        <span>Status</span>
        <select value={status} onChange={(e) => setStatus(e.target.value as PaperStatus)}>
          {STATUS_MENU.filter((s) => s !== "inbox").map((s) => (
            <option key={s} value={s}>
              {STATUS_LABEL[s]}
            </option>
          ))}
        </select>
      </label>
      <div className="form-actions">
        <button type="submit" className="btn btn-primary" disabled={!ref.trim() || add.isPending}>
          {add.isPending ? <Spinner /> : <Icon name="plus" />} Add
        </button>
        <button type="button" className="btn btn-ghost" onClick={onDone}>
          Cancel
        </button>
      </div>
    </form>
  );
}
