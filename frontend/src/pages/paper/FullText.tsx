import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { api, isNotFound } from "../../api/client";
import { qk } from "../../api/queries";
import type { PaperDetail, PaperTextInfo } from "../../api/types";
import { Icon, Spinner } from "../../components/Icon";
import { useToast } from "../../components/Toast";
import { ErrorBox, Segmented, SkeletonLines } from "../../components/ui";
import { fmtDateTime, pluralize, relTime } from "../../lib/format";
import { useElapsed } from "../../lib/hooks";

/** Pages loaded per request (GET /api/papers/{id}/text?pages=a-b). */
const CHUNK = 5;
const chunkStart = (page: number) => Math.floor((page - 1) / CHUNK) * CHUNK + 1;

const SOURCE_TEXT: Record<string, string> = { arxiv: "arXiv PDF", zotero: "Zotero PDF" };

/** `?page=N` of the current URL (a deep link into the reader), or null. */
function usePageParam(): number | null {
  const [params] = useSearchParams();
  const raw = params.get("page");
  const n = raw && /^\d{1,5}$/.test(raw) ? Number(raw) : 0;
  return n >= 1 ? n : null;
}

/**
 * "Full text": whether the paper's PDF text is indexed (paper.full_text), "Fetch now", and a reader that
 * loads a few pages at a time. `?page=N` (and `#fulltext`) open the reader at that page.
 */
export function FullTextSection({ paper }: { paper: PaperDetail }) {
  const qc = useQueryClient();
  const toast = useToast();
  const { hash } = useLocation();
  const pageParam = usePageParam();
  const info = paper.full_text ?? null;
  const ready = info?.status === "ready";
  const deepLinked = hash === "#fulltext" || pageParam != null;
  const [open, setOpen] = useState(deepLinked && ready);
  const section = useRef<HTMLElement>(null);
  const readerId = useId();

  // Deep link: open the reader (at ?page=N) or at least bring the section into view.
  useEffect(() => {
    if (!deepLinked) return;
    if (ready) setOpen(true);
    if (!ready || pageParam == null) section.current?.scrollIntoView({ block: "start" });
  }, [hash, pageParam, ready]); // deepLinked derives from hash + pageParam

  const fetchNow = useMutation({
    mutationFn: () => api.fetchPaperText(paper.id),
    onSuccess: (ti: PaperTextInfo) => {
      qc.setQueryData<PaperDetail>(qk.paper(paper.id), (old) => (old ? { ...old, full_text: ti } : old));
      qc.removeQueries({ queryKey: ["paper-text", paper.id] });
      qc.invalidateQueries({ queryKey: qk.fulltext });
      qc.invalidateQueries({ queryKey: ["search"], refetchType: "none" });
      qc.invalidateQueries({ queryKey: ["passages"], refetchType: "none" });
      if (ti.status === "ready") {
        toast.success(`Full text ready: ${pluralize(ti.pages ?? 0, "page")}`);
        setOpen(true);
      } else if (ti.status === "unavailable") {
        toast.info("No PDF found for this paper on arXiv or in Zotero.");
      } else {
        toast.error(`Couldn't get the full text: ${ti.error ?? "unknown error"}`);
      }
    },
    onError: (err) => toast.error(`Couldn't fetch the full text: ${err.message}`),
  });
  const elapsed = useElapsed(fetchNow.isPending);

  let status;
  if (fetchNow.isPending) {
    status = (
      <p className="ft-status muted small" role="status">
        <Spinner size={12} /> Downloading the PDF and extracting its text… {elapsed > 0 && `${elapsed}s`}
      </p>
    );
  } else if (!info) {
    status = (
      <div className="ft-status">
        <p className="muted small">
          Not fetched yet. Full texts of library papers are fetched in the background and indexed for search.
        </p>
        <button type="button" className="btn btn-sm" onClick={() => fetchNow.mutate()}>
          <Icon name="download" /> Fetch now
        </button>
      </div>
    );
  } else if (info.status === "ready") {
    status = (
      <div className="ft-status">
        <p className="small">
          <Icon name="check" size={14} /> {info.pages != null ? pluralize(info.pages, "page") : "Indexed"}
          {info.source && <span className="muted"> · {SOURCE_TEXT[info.source] ?? info.source}</span>}
          <span className="muted" title={fmtDateTime(info.fetched_at)}>
            {" "}
            · indexed {relTime(info.fetched_at)}
          </span>
        </p>
        <button
          type="button"
          className={`btn btn-sm${open ? " is-on" : ""}`}
          aria-expanded={open}
          aria-controls={readerId}
          onClick={() => setOpen(!open)}
        >
          <Icon name="read" /> {open ? "Hide full text" : "Read full text"}
        </button>
      </div>
    );
  } else if (info.status === "failed") {
    status = (
      <div className="ft-status">
        <p className="error-text small">
          Couldn't get the full text{info.error ? `: ${info.error}` : "."}{" "}
          <span className="muted">(tried {relTime(info.fetched_at)})</span>
        </p>
        <button type="button" className="btn btn-sm" onClick={() => fetchNow.mutate()}>
          <Icon name="refresh" /> Retry
        </button>
      </div>
    );
  } else {
    status = (
      <div className="ft-status">
        <p className="muted small">
          No PDF available: it isn't on arXiv and Zotero has no PDF attached{info.error ? ` (${info.error})` : ""}.
        </p>
        <button type="button" className="link-btn small" onClick={() => fetchNow.mutate()}>
          Check again
        </button>
      </div>
    );
  }

  return (
    <section ref={section} id="fulltext" className="paper-section ft" aria-labelledby="ft-h">
      <h2 id="ft-h" className="section-title">
        <Icon name="pdf" size={16} /> Full text
      </h2>
      {status}
      {ready && open && (
        <div id={readerId}>
          <Reader paperId={paper.id} total={info?.pages ?? null} target={pageParam} />
        </div>
      )}
    </section>
  );
}

/**
 * PDF text split into paragraphs: pdftotext emits one line per printed line, so lines are joined and a
 * short line ending a sentence closes the paragraph. Hyphenated line ends are joined without a space.
 */
function paragraphs(text: string): string[] {
  const lines = text.replace(/\r/g, "").split("\n");
  const lens = lines
    .map((l) => l.trim().length)
    .filter((n) => n > 0)
    .sort((a, b) => a - b);
  const median = lens.length ? lens[Math.floor(lens.length / 2)] : 0;
  const out: string[] = [];
  let cur = "";
  const flush = () => {
    if (cur) out.push(cur);
    cur = "";
  };
  for (const raw of lines) {
    const line = raw.trim();
    if (!line) {
      flush();
      continue;
    }
    cur = !cur ? line : cur.endsWith("-") ? cur + line : `${cur} ${line}`;
    if (/[.?!:]["')\]]?$/.test(line) && line.length < median * 0.75) flush();
  }
  flush();
  return out;
}

type Layout = "reflow" | "lines";

function Reader({ paperId, total, target: rawTarget }: { paperId: string; total: number | null; target: number | null }) {
  // A link to a page past the end (stale, or the PDF changed) opens the last page.
  const target = rawTarget != null && total ? Math.min(rawTarget, total) : rawTarget;
  const [start, setStart] = useState(() => chunkStart(target ?? 1));
  const [focus, setFocus] = useState<number | null>(target); // page to scroll to once it is loaded
  const [marked, setMarked] = useState<number | null>(target); // the deep-linked page, highlighted
  const [layout, setLayout] = useState<Layout>("reflow");
  const box = useRef<HTMLDivElement>(null);

  const text = useInfiniteQuery({
    queryKey: qk.paperText(paperId, start),
    queryFn: ({ pageParam, signal }) => api.paperText(paperId, `${pageParam}-${pageParam + CHUNK - 1}`, signal),
    initialPageParam: start,
    getNextPageParam: (last) => {
      const max = last.pages.length ? last.pages[last.pages.length - 1].page : 0;
      return max > 0 && max < last.total_pages ? max + 1 : undefined;
    },
    getPreviousPageParam: (first) => {
      const min = first.pages.length ? first.pages[0].page : 1;
      return min > 1 ? Math.max(1, min - CHUNK) : undefined;
    },
    staleTime: 10 * 60_000,
  });
  const pages = useMemo(() => text.data?.pages.flatMap((r) => r.pages) ?? [], [text.data]);
  const totalPages = text.data?.pages[0]?.total_pages ?? total ?? 0;

  const jump = (n: number) => {
    setFocus(n);
    setMarked(n);
    if (!pages.some((p) => p.page === n)) setStart(chunkStart(n));
  };

  // A new ?page=N while the reader is open (another search result for this paper).
  const firstTarget = useRef(true);
  useEffect(() => {
    if (firstTarget.current) {
      firstTarget.current = false;
      return;
    }
    if (target != null) jump(target);
  }, [target]); // only on a new target; jump() reads the pages of this render

  // A page past the end (stale link): fall back to the last chunk.
  useEffect(() => {
    if (text.isSuccess && !pages.length && totalPages > 0 && start > 1) {
      setFocus((f) => (f != null && f > totalPages ? totalPages : f));
      setMarked(null);
      setStart(chunkStart(totalPages));
    }
  }, [text.isSuccess, pages.length, totalPages, start]);

  // Scroll to the requested page once it is on screen.
  useEffect(() => {
    if (focus == null) return;
    const el = box.current?.querySelector<HTMLElement>(`[data-page="${focus}"]`);
    if (!el) return;
    el.scrollIntoView({ block: "start" });
    setFocus(null);
  }, [focus, pages]);

  if (text.isLoading) return <SkeletonLines lines={8} />;
  if (text.isError) {
    return isNotFound(text.error) ? (
      <p className="muted small">The text isn't available right now — it may be being re-indexed. Try again in a minute.</p>
    ) : (
      <ErrorBox error={text.error} onRetry={() => text.refetch()} />
    );
  }

  const first = pages[0]?.page ?? start;
  const last = pages.length ? pages[pages.length - 1].page : start;

  return (
    <div className="ft-reader-wrap">
      <div className="ft-toolbar">
        {totalPages > 1 && (
          <label className="ft-jump">
            <span className="control-label">Page</span>
            <select value="" aria-label="Jump to page" onChange={(e) => e.target.value && jump(Number(e.target.value))}>
              <option value="">
                {first === last ? first : `${first}–${last}`} of {totalPages}
              </option>
              {Array.from({ length: totalPages }, (_, i) => i + 1).map((n) => (
                <option key={n} value={n}>
                  {n}
                </option>
              ))}
            </select>
          </label>
        )}
        <Segmented<Layout>
          label="Text layout"
          size="sm"
          value={layout}
          onChange={setLayout}
          options={[
            { value: "reflow", label: "Paragraphs", title: "Lines joined into paragraphs" },
            { value: "lines", label: "Lines", title: "Line breaks as extracted from the PDF" },
          ]}
        />
      </div>
      <div ref={box} className={`ft-reader${text.isFetching && !text.isFetchingNextPage && !text.isFetchingPreviousPage ? " is-stale" : ""}`}>
        {text.hasPreviousPage && (
          <div className="ft-more">
            <button type="button" className="btn btn-sm btn-ghost" disabled={text.isFetchingPreviousPage} onClick={() => void text.fetchPreviousPage()}>
              {text.isFetchingPreviousPage ? <Spinner /> : <Icon name="arrowUp" />} Earlier pages ({Math.max(1, first - CHUNK)}–{first - 1})
            </button>
          </div>
        )}
        {pages.map((pg) => (
          <section
            key={pg.page}
            data-page={pg.page}
            className={`ft-page${pg.page === marked ? " is-target" : ""}`}
            aria-label={`Page ${pg.page}`}
          >
            <div className="ft-page-head">
              <span className="control-label">
                Page {pg.page}
                {totalPages ? ` / ${totalPages}` : ""}
              </span>
            </div>
            {!pg.text.trim() ? (
              <p className="muted small">(no text on this page — a figure or a scan)</p>
            ) : layout === "lines" ? (
              <div className="ft-text ft-lines">{pg.text}</div>
            ) : (
              <div className="ft-text">
                {paragraphs(pg.text).map((para, i) => (
                  <p key={i}>{para}</p>
                ))}
              </div>
            )}
          </section>
        ))}
        {text.hasNextPage && (
          <div className="ft-more">
            <button type="button" className="btn btn-sm" disabled={text.isFetchingNextPage} onClick={() => void text.fetchNextPage()}>
              {text.isFetchingNextPage ? <Spinner /> : <Icon name="chevronDown" />} Next pages ({last + 1}–
              {Math.min(totalPages, last + CHUNK)} of {totalPages})
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
