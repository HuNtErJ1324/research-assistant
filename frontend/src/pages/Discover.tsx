import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { qk, storePaper, useStatus } from "../api/queries";
import type { DiscoverPrioritize, DiscoverRequest, DiscoverResponse, DiscoverResult } from "../api/types";
import { Icon, Spinner } from "../components/Icon";
import { PaperLink } from "../components/PaperNav";
import { useToast } from "../components/Toast";
import { EmptyState, ErrorBox, SkeletonCards, StatusPill } from "../components/ui";
import { authorsShort, fmtDate, splitList } from "../lib/format";
import { useElapsed } from "../lib/hooks";

type Tab = "search" | "for_you" | "hot";

const PRIORITIZE: { value: DiscoverPrioritize; label: string }[] = [
  { value: "default", label: "Best match" },
  { value: "recency", label: "Most recent" },
  { value: "popular", label: "Most popular" },
  { value: "historical", label: "Foundational" },
];

export function DiscoverPage() {
  const status = useStatus();
  const claude = status.data?.claude?.state;
  if (claude === "missing" || claude === "signed_out") {
    return (
      <div className="page page-narrow">
        <DiscoverHead />
        <EmptyState icon="discover" title="Connect Claude to search alphaXiv">
          <p>
            Discover searches alphaXiv and its For you and Hot feeds through this server's Claude Code login,{" "}
            {claude === "missing" ? "and Claude Code isn't installed here yet." : "which isn't signed in yet."} Your
            library, search, projects and notes work without it.
          </p>
          <Link to="/settings#connections" className="btn btn-primary">
            <Icon name="settings" /> Settings → Connections
          </Link>
        </EmptyState>
      </div>
    );
  }
  if (!status.data) {
    return (
      <div className="page page-narrow">
        <DiscoverHead />
        {status.isError ? <ErrorBox error={status.error} onRetry={() => status.refetch()} /> : <SkeletonCards count={3} />}
      </div>
    );
  }
  return <DiscoverWithClaude />;
}

function DiscoverHead() {
  return (
    <header className="page-head">
      <div>
        <h1 className="page-title">Discover</h1>
        <p className="muted">Search alphaXiv, or browse what's new for you.</p>
      </div>
    </header>
  );
}

function DiscoverWithClaude() {
  const [tab, setTab] = useState<Tab>("for_you");
  const [question, setQuestion] = useState("");
  const [keywords, setKeywords] = useState("");
  const [prioritize, setPrioritize] = useState<DiscoverPrioritize>("default");
  const [results, setResults] = useState<DiscoverResponse | null>(null);
  const [lastQuery, setLastQuery] = useState<DiscoverRequest | null>(null);

  const search = useMutation({
    mutationFn: (req: DiscoverRequest) => api.discover(req),
    onSuccess: (r) => setResults(r),
  });
  const elapsed = useElapsed(search.isPending);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const q = question.trim();
    if (q.length < 2) return;
    const req: DiscoverRequest = { question: q, prioritize, keywords: splitList(keywords) };
    setLastQuery(req);
    setTab("search");
    search.mutate(req);
  };

  /** Reflect a save in the local search results. */
  const markSaved = (paperId: string, status: DiscoverResult["status"]) =>
    setResults((r) =>
      r ? { ...r, results: r.results.map((x) => (x.paper_id === paperId ? { ...x, status, in_library: true } : x)) } : r,
    );

  return (
    <div className="page page-narrow">
      <DiscoverHead />

      <form className="card discover-form" onSubmit={submit}>
        <label className="field">
          <span>What are you looking for?</span>
          <input
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="e.g. sampling diffusion models in fewer steps"
            maxLength={500}
            aria-label="Research question"
          />
        </label>
        <div className="form-row">
          <label className="field grow">
            <span>Keywords (optional, comma separated)</span>
            <input value={keywords} onChange={(e) => setKeywords(e.target.value)} placeholder="flow matching, distillation, consistency models" />
          </label>
          <label className="field">
            <span>Prioritise</span>
            <select value={prioritize} onChange={(e) => setPrioritize(e.target.value as DiscoverPrioritize)}>
              {PRIORITIZE.map((p) => (
                <option key={p.value} value={p.value}>
                  {p.label}
                </option>
              ))}
            </select>
          </label>
          <button type="submit" className="btn btn-primary" disabled={question.trim().length < 2 || search.isPending}>
            {search.isPending ? <Spinner /> : <Icon name="search" />} Search
          </button>
        </div>
      </form>

      <div className="tabs" role="tablist" aria-label="Discover sources">
        {(lastQuery || search.isPending) && (
          <button type="button" role="tab" aria-selected={tab === "search"} className={tab === "search" ? "active" : ""} onClick={() => setTab("search")}>
            Search results
          </button>
        )}
        <button type="button" role="tab" aria-selected={tab === "for_you"} className={tab === "for_you" ? "active" : ""} onClick={() => setTab("for_you")}>
          For you
        </button>
        <button type="button" role="tab" aria-selected={tab === "hot"} className={tab === "hot" ? "active" : ""} onClick={() => setTab("hot")}>
          Hot
        </button>
      </div>

      {tab === "search" ? (
        search.isPending ? (
          <div>
            <p className="muted small" role="status">
              <Spinner size={12} /> Searching alphaXiv… {elapsed}s (searches take 10–40 s)
            </p>
            <SkeletonCards count={4} />
          </div>
        ) : search.isError ? (
          <ErrorBox error={search.error} onRetry={() => lastQuery && search.mutate(lastQuery)} />
        ) : results ? (
          <ResultList results={results.results} cached={results.cached} onSaved={markSaved} />
        ) : null
      ) : (
        <Feed kind={tab} />
      )}
    </div>
  );
}

function Feed({ kind }: { kind: "for_you" | "hot" }) {
  const qc = useQueryClient();
  const feed = useQuery({
    queryKey: qk.discoverFeed(kind),
    queryFn: () => api.discoverFeed(kind, 30),
    staleTime: 10 * 60_000,
    retry: false, // each attempt is a slow alphaXiv round trip; the error box offers Retry
  });
  const elapsed = useElapsed(feed.isLoading);
  const markSaved = (paperId: string, status: DiscoverResult["status"]) =>
    qc.setQueryData<DiscoverResponse>(qk.discoverFeed(kind), (old) =>
      old
        ? { ...old, results: old.results.map((x) => (x.paper_id === paperId ? { ...x, status, in_library: true } : x)) }
        : old,
    );

  if (feed.isLoading) {
    return (
      <div>
        <p className="muted small" role="status">
          <Spinner size={12} /> Loading the {kind === "hot" ? "hot" : "for-you"} feed… {elapsed > 1 && `${elapsed}s`}
        </p>
        <SkeletonCards count={4} />
      </div>
    );
  }
  if (feed.isError) return <ErrorBox error={feed.error} onRetry={() => feed.refetch()} />;
  return <ResultList results={feed.data?.results ?? []} cached={feed.data?.cached ?? false} onSaved={markSaved} />;
}

function ResultList({
  results,
  cached,
  onSaved,
}: {
  results: DiscoverResult[];
  cached: boolean;
  onSaved: (paperId: string, status: DiscoverResult["status"]) => void;
}) {
  if (!results.length) {
    return (
      <EmptyState icon="search" title="No results">
        <p>Try a broader question or different keywords.</p>
      </EmptyState>
    );
  }
  return (
    <>
      <p className="muted small">
        {results.length} papers{cached ? " · cached" : ""}
      </p>
      <ul className="stack discover-list">
        {results.map((r) => (
          <DiscoverCard key={r.paper_id} r={r} onSaved={onSaved} />
        ))}
      </ul>
    </>
  );
}

function DiscoverCard({
  r,
  onSaved,
}: {
  r: DiscoverResult;
  onSaved: (paperId: string, status: DiscoverResult["status"]) => void;
}) {
  const qc = useQueryClient();
  const toast = useToast();
  const save = useMutation({
    mutationFn: () => api.discoverSave({ arxiv_id: r.arxiv_id!, status: "to_read" }),
    onSuccess: (paper) => {
      storePaper(qc, paper);
      onSaved(r.paper_id, paper.status);
      qc.invalidateQueries({ queryKey: ["papers"], refetchType: "none" });
      qc.invalidateQueries({ queryKey: qk.status });
      toast.success(`Added to your reading list: “${paper.title}”`);
    },
    onError: (err) => toast.error(`Couldn't add: ${err.message}`),
  });
  const inLibrary = r.in_library && r.status !== "inbox";
  const known = r.status != null; // a local paper row exists → drawer works

  return (
    <li className="card discover-card">
      <h3 className="paper-title">
        {known ? (
          <PaperLink id={r.paper_id}>{r.title}</PaperLink>
        ) : (
          <a href={r.url} target="_blank" rel="noopener noreferrer">
            {r.title}
          </a>
        )}
      </h3>
      <div className="meta">
        {r.authors.length > 0 && <span className="meta-authors">{authorsShort(r.authors)}</span>}
        {r.published_date && <span>{fmtDate(r.published_date)}</span>}
        {r.votes != null && (
          <span title="alphaXiv votes">
            <Icon name="arrowUp" size={13} /> {r.votes}
          </span>
        )}
        {r.views != null && (
          <span title="alphaXiv views">
            <Icon name="eye" size={13} /> {r.views.toLocaleString()}
          </span>
        )}
        {r.status && <StatusPill status={r.status} />}
      </div>
      {r.orgs.length > 0 && <p className="orgs small muted">{r.orgs.slice(0, 5).join(" · ")}{r.orgs.length > 5 ? " …" : ""}</p>}
      {r.snippet && <p className="snippet clamp-3">{r.snippet}</p>}
      <div className="card-actions">
        {inLibrary ? (
          <span className="done-mark">
            <Icon name="check" /> In library
          </span>
        ) : (
          <button
            type="button"
            className="btn btn-primary btn-sm"
            disabled={!r.arxiv_id || save.isPending}
            title={r.arxiv_id ? undefined : "Only arXiv papers can be added from here"}
            onClick={() => save.mutate()}
          >
            {save.isPending ? <Spinner /> : <Icon name="bookmark" />} Add to reading list
          </button>
        )}
        <span className="spacer" />
        <a className="btn btn-ghost btn-sm" href={r.url} target="_blank" rel="noopener noreferrer" aria-label="Open on alphaXiv">
          <Icon name="external" /> <span className="hide-sm">alphaXiv</span>
        </a>
      </div>
    </li>
  );
}
