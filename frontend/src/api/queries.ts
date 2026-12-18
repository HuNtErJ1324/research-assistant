/**
 * React Query keys, shared queries and the cache-aware mutations (optimistic status / feedback
 * updates with rollback). Page-specific one-off queries live next to their page.
 */
import {
  type InfiniteData,
  type QueryClient,
  type QueryKey,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useToast } from "../components/Toast";
import { useLatest } from "../lib/hooks";
import { api, isNotFound, type DocumentQuery, type PaperQuery, type PassageQuery } from "./client";
import type {
  Brief,
  BriefItem,
  DiscoverResponse,
  Document,
  DocumentCreate,
  Feedback,
  Job,
  JobKind,
  PaperDetail,
  PaperList,
  PaperPatch,
  PaperQA,
  PaperStatus,
  PaperSummary,
  Project,
  ProjectRole,
} from "./types";

export const qk = {
  status: ["status"] as const,
  me: ["me"] as const,
  settings: ["settings"] as const,
  jobs: ["jobs"] as const,
  job: (id: number) => ["job", id] as const,
  papers: (q: PaperQuery) => ["papers", q] as const,
  paper: (id: string) => ["paper", id] as const,
  overview: (id: string) => ["overview", id] as const,
  tags: ["tags"] as const,
  folders: ["folders"] as const,
  briefs: ["briefs"] as const,
  brief: (date: string | "today") => ["brief", date] as const,
  discoverFeed: (kind: "hot" | "for_you") => ["discover-feed", kind] as const,
  interests: ["interests"] as const,
  github: ["github"] as const,
  projects: ["projects"] as const,
  project: (id: number) => ["project", id] as const,
  projectSuggestions: (id: number) => ["project-suggestions", id] as const,
  bibtex: (paperId: string) => ["bibtex", paperId] as const,
  zotero: ["zotero"] as const,
  zoteroCollections: ["zotero-collections"] as const,
  search: (q: string) => ["search", q] as const,
  passages: (q: Omit<PassageQuery, "offset">) => ["passages", q] as const,
  documents: (q: DocumentQuery) => ["documents", q] as const,
  document: (id: number) => ["document", id] as const,
  paperText: (id: string, start: number) => ["paper-text", id, start] as const,
  fulltext: ["fulltext"] as const,
  sources: ["sources"] as const,
};

// ---------------------------------------------------------------------------------------------
// Shared queries
// ---------------------------------------------------------------------------------------------
export function useStatus() {
  return useQuery({
    queryKey: qk.status,
    queryFn: api.status,
    refetchInterval: 10_000, // paused automatically while the page is hidden
    staleTime: 5_000,
  });
}

/**
 * The agent harness's state while no agent run can start on the server ("missing": not installed, "signed_out"),
 * else null (also while the status loads). Buttons that only work through the harness are replaced by ConnectClaude.
 */
export function useClaudeBlocked(): "missing" | "signed_out" | null {
  const state = useStatus().data?.claude?.state;
  return state === "missing" || state === "signed_out" ? state : null;
}

export function useSettings() {
  return useQuery({ queryKey: qk.settings, queryFn: api.settings, staleTime: 60_000 });
}

export function useMe() {
  return useQuery({ queryKey: qk.me, queryFn: api.me, staleTime: 5 * 60_000 });
}

export function useTags() {
  return useQuery({ queryKey: qk.tags, queryFn: api.tags, staleTime: 60_000 });
}

export function useFolders() {
  return useQuery({ queryKey: qk.folders, queryFn: api.folders, staleTime: 5 * 60_000 });
}

/**
 * A question still "running" this long after it was asked has lost its job (the server restarted while
 * answering; the server fails such rows at startup). Answers time out well before this (5 min).
 */
export const QA_STALE_MS = 10 * 60_000;

export function isQaStale(qa: PaperQA, now = Date.now()): boolean {
  return qa.status === "running" && now - Date.parse(qa.created_at) > QA_STALE_MS;
}

export function usePaper(id: string | null | undefined) {
  return useQuery({
    queryKey: qk.paper(id ?? ""),
    queryFn: () => api.paper(id!),
    enabled: !!id,
    // While an "Ask this paper" answer is being produced, poll until it is ready (not for stalled ones).
    refetchInterval: (q) => (q.state.data?.qa.some((x) => x.status === "running" && !isQaStale(x)) ? 2500 : false),
  });
}

export function useProjects() {
  return useQuery({ queryKey: qk.projects, queryFn: () => api.projects(), staleTime: 60_000 });
}

export function useProject(id: number | null) {
  return useQuery({ queryKey: qk.project(id ?? -1), queryFn: () => api.project(id!), enabled: id != null });
}

export function useZotero() {
  return useQuery({ queryKey: qk.zotero, queryFn: api.zotero, staleTime: 30_000 });
}

export const PAGE_SIZE = 50;

export function usePapersInfinite(query: PaperQuery) {
  return useInfiniteQuery({
    queryKey: qk.papers(query),
    queryFn: ({ pageParam, signal }) => api.papers({ ...query, limit: PAGE_SIZE, offset: pageParam }, signal),
    initialPageParam: 0,
    getNextPageParam: (last, pages) => {
      const loaded = pages.reduce((n, p) => n + p.items.length, 0);
      return loaded < last.total && last.items.length > 0 ? loaded : undefined;
    },
    placeholderData: (prev) => prev,
    staleTime: 15_000,
  });
}

/** A brief by date, or today's ("today"). `null` when it doesn't exist yet (404). */
export function useBrief(date: string | "today") {
  return useQuery({
    queryKey: qk.brief(date),
    queryFn: async (): Promise<Brief | null> => {
      try {
        return date === "today" ? await api.briefToday() : await api.brief(date);
      } catch (err) {
        if (isNotFound(err)) return null;
        throw err;
      }
    },
    refetchInterval: (q) => (q.state.data?.status === "running" ? 4000 : false),
  });
}

export function useBriefs() {
  return useQuery({ queryKey: qk.briefs, queryFn: () => api.briefs(60), staleTime: 60_000 });
}

// ---------------------------------------------------------------------------------------------
// Search over everything, documents, sources, full text (docs/SOURCES.md)
// ---------------------------------------------------------------------------------------------
/** GET /api/search: papers + passages + documents for one query. */
export function useSearchAll(q: string, limit = 8) {
  return useQuery({
    queryKey: [...qk.search(q), limit],
    queryFn: ({ signal }) => api.searchAll(q, limit, signal),
    enabled: !!q,
    placeholderData: (prev) => prev,
    staleTime: 15_000,
  });
}

export const PASSAGE_PAGE_SIZE = 20;

/** GET /api/passages, paged ("Show more passages"). */
export function usePassagesInfinite(query: Omit<PassageQuery, "limit" | "offset">, enabled = true) {
  const q = { ...query, limit: PASSAGE_PAGE_SIZE };
  return useInfiniteQuery({
    queryKey: qk.passages(q),
    queryFn: ({ pageParam, signal }) => api.passages({ ...q, offset: pageParam }, signal),
    initialPageParam: 0,
    getNextPageParam: (last, pages) => {
      const loaded = pages.reduce((n, p) => n + p.items.length, 0);
      return loaded < last.total && last.items.length > 0 ? loaded : undefined;
    },
    enabled: enabled && !!query.q,
    staleTime: 15_000,
  });
}

/** GET /api/documents, paged (newest first, or by relevance with `q`). */
export function useDocumentsInfinite(query: Omit<DocumentQuery, "limit" | "offset">) {
  return useInfiniteQuery({
    queryKey: qk.documents(query),
    queryFn: ({ pageParam, signal }) => api.documents({ ...query, limit: PAGE_SIZE, offset: pageParam }, signal),
    initialPageParam: 0,
    getNextPageParam: (last, pages) => {
      const loaded = pages.reduce((n, p) => n + p.items.length, 0);
      return loaded < last.total && last.items.length > 0 ? loaded : undefined;
    },
    placeholderData: (prev) => prev,
    staleTime: 15_000,
  });
}

export function useDocument(id: number | null) {
  return useQuery({ queryKey: qk.document(id ?? -1), queryFn: () => api.document(id!), enabled: id != null });
}

/** GET /api/fulltext; `poll` while the fulltext job runs. */
export function useFullTextStatus(poll = false) {
  return useQuery({ queryKey: qk.fulltext, queryFn: api.fulltext, staleTime: 30_000, refetchInterval: poll ? 5000 : false });
}

export function useSources() {
  return useQuery({
    queryKey: qk.sources,
    queryFn: api.sources,
    staleTime: 30_000,
    // While a source is syncing, poll so its status, counts and errors update.
    refetchInterval: (q) =>
      q.state.data?.some((s) => s.last_status === "queued" || s.last_status === "running") ? 4000 : false,
  });
}

/**
 * A document changed on the server: mark what shows it stale. `paperIds` / `projectIds` are the
 * papers and projects it is (or was) linked to — their pages list their documents.
 */
export function documentChanged(qc: QueryClient, paperIds: string[] = [], projectIds: (number | null | undefined)[] = []): void {
  qc.invalidateQueries({ queryKey: ["documents"] });
  qc.invalidateQueries({ queryKey: ["search"], refetchType: "none" });
  qc.invalidateQueries({ queryKey: ["passages"], refetchType: "none" });
  for (const id of new Set(paperIds)) qc.invalidateQueries({ queryKey: qk.paper(id) });
  for (const id of new Set(projectIds)) if (id != null) qc.invalidateQueries({ queryKey: qk.project(id) });
}

/** Create a note (optionally about papers / in a project) and open it in the editor. */
export function useCreateNote() {
  const qc = useQueryClient();
  const toast = useToast();
  const navigate = useNavigate();
  return useMutation({
    mutationFn: (req: DocumentCreate) => api.createDocument(req),
    onSuccess: (doc: Document, req) => {
      qc.setQueryData(qk.document(doc.id), doc);
      documentChanged(qc, req.paper_ids ?? [], [req.project_id]);
      navigate(`/notes/${doc.id}`, { state: { fresh: true } });
    },
    onError: (err) => toast.error(`Couldn't create the note: ${err.message}`),
  });
}

// ---------------------------------------------------------------------------------------------
// Jobs
// ---------------------------------------------------------------------------------------------
const isFinished = (j: Job | undefined) => j?.status === "succeeded" || j?.status === "failed";

/** Poll GET /api/jobs/{id} until it finishes; `onDone` fires once per job when it does. */
export function usePollJob(jobId: number | null | undefined, onDone?: (job: Job) => void) {
  const onDoneRef = useLatest(onDone);
  const firedFor = useRef<number | null>(null);
  const query = useQuery({
    queryKey: qk.job(jobId ?? -1),
    queryFn: () => api.job(jobId!),
    enabled: jobId != null,
    refetchInterval: (q) => (isFinished(q.state.data) ? false : 1500),
    staleTime: 0,
  });
  const job = jobId != null ? query.data : undefined;
  useEffect(() => {
    if (job && isFinished(job) && firedFor.current !== job.id) {
      firedFor.current = job.id;
      onDoneRef.current?.(job);
    }
  }, [job, onDoneRef]);
  return { job, error: query.error };
}

/**
 * Trigger a job kind and follow it. Adopts an already-running job of the same kind (from
 * /api/status) so progress survives navigation.
 */
export function useJobRunner(
  kind: JobKind,
  opts: { onDone?: (job: Job) => void; successMessage?: string; invalidate?: QueryKey[] } = {},
) {
  const qc = useQueryClient();
  const toast = useToast();
  const status = useStatus();
  const [localId, setLocalId] = useState<number | null>(null);
  const adopted = status.data?.jobs_running.find((j) => j.kind === kind)?.id ?? null;
  const jobId = localId ?? adopted;

  const { job } = usePollJob(jobId, (j) => {
    const startedHere = j.id === localId;
    setLocalId(null);
    for (const key of opts.invalidate ?? []) qc.invalidateQueries({ queryKey: key });
    qc.invalidateQueries({ queryKey: qk.status });
    qc.invalidateQueries({ queryKey: qk.jobs });
    if (j.status === "succeeded") {
      // Only announce success for jobs started from this screen (not scheduled ones we merely watched).
      if (opts.successMessage && startedHere) toast.success(opts.successMessage);
    } else {
      toast.error(`${kind.replace(/_/g, " ")} failed: ${j.error ?? "unknown error"}`);
    }
    opts.onDone?.(j);
  });

  const start = useMutation({
    mutationFn: () => api.runJob(kind),
    onSuccess: (j) => {
      setLocalId(j.id);
      qc.setQueryData(qk.job(j.id), j);
      qc.invalidateQueries({ queryKey: qk.status });
    },
    onError: (err) => toast.error(err.message),
  });

  const running = start.isPending || (!!job && !isFinished(job)) || (jobId != null && !job);
  return { start: () => start.mutate(), job, running };
}

// ---------------------------------------------------------------------------------------------
// Paper cache helpers
// ---------------------------------------------------------------------------------------------
const SUMMARY_KEYS: (keyof PaperSummary)[] = [
  "id", "arxiv_id", "title", "authors", "abstract", "published_date", "categories", "url", "pdf_url",
  "source", "status", "priority", "rating", "tags", "folders", "in_alphaxiv", "has_notes", "est_minutes",
  "venue", "cite_key", "added_at", "status_changed_at",
];

function summaryOf(p: PaperDetail): Partial<PaperSummary> {
  const out: Partial<PaperSummary> = {};
  for (const k of SUMMARY_KEYS) (out as Record<string, unknown>)[k] = p[k];
  return out;
}

function fieldsFromPatch(patch: PaperPatch): Partial<PaperSummary> {
  const out: Partial<PaperSummary> = {};
  if (patch.status) {
    out.status = patch.status;
    out.status_changed_at = new Date().toISOString();
  }
  if (patch.priority != null) out.priority = patch.priority;
  if (patch.rating != null) out.rating = patch.rating === 0 ? null : patch.rating;
  if (patch.tags) out.tags = patch.tags;
  if (patch.est_minutes !== undefined) out.est_minutes = patch.est_minutes;
  return out;
}

const PAPER_CACHE_ROOTS: QueryKey[] = [["paper"], ["papers"], ["brief"], ["discover-feed"]];

/** Stop in-flight fetches of paper data so they can't overwrite an optimistic update. */
async function cancelPaperQueries(qc: QueryClient): Promise<void> {
  await Promise.all(PAPER_CACHE_ROOTS.map((queryKey) => qc.cancelQueries({ queryKey })));
}

/** The freshest cached copy of paper `id`: its detail, else a list row, else a brief item. */
function findCachedPaper(qc: QueryClient, id: string): Partial<PaperSummary> | undefined {
  const detail = qc.getQueryData<PaperDetail>(qk.paper(id));
  if (detail) return detail;
  for (const [, data] of qc.getQueriesData<InfiniteData<PaperList>>({ queryKey: ["papers"] })) {
    for (const pg of data?.pages ?? []) {
      const row = pg.items.find((it) => it.id === id);
      if (row) return row;
    }
  }
  for (const [, data] of qc.getQueriesData<Brief | null>({ queryKey: ["brief"] })) {
    const item = data?.items?.find((it) => it.paper.id === id);
    if (item) return item.paper;
  }
  return undefined;
}

// Optimistic writes claim the (scope, field) pairs they change, scope being a paper id or a brief
// item. A failed mutation rolls back only the fields it still owns: other papers, other fields, and
// fields a later mutation (which may have succeeded) wrote keep their values.
let optimisticSeq = 0;
const fieldOwner = new Map<string, number>(); // "<scope>\n<field>" → number of the latest claim

function claimFields(scope: string, fields: readonly string[]): number {
  const n = ++optimisticSeq;
  for (const f of fields) fieldOwner.set(`${scope}\n${f}`, n);
  return n;
}

/** Release claim `n`; returns the fields it still owned (no later optimistic write took them over). */
function releaseFields(scope: string, fields: readonly string[], n: number): string[] {
  const owned = fields.filter((f) => fieldOwner.get(`${scope}\n${f}`) === n);
  for (const f of owned) fieldOwner.delete(`${scope}\n${f}`);
  return owned;
}

function pick<T extends object>(obj: T, keys: readonly string[]): Partial<T> {
  const out: Record<string, unknown> = {};
  for (const k of keys) if (k in obj) out[k] = (obj as Record<string, unknown>)[k];
  return out as Partial<T>;
}

/** Merge `fields` into every cached copy of paper `id` (detail, lists, briefs, discover feeds). */
export function patchPaperEverywhere(qc: QueryClient, id: string, fields: Partial<PaperSummary>): void {
  qc.setQueryData<PaperDetail>(qk.paper(id), (old) => (old ? { ...old, ...fields } : old));
  qc.setQueriesData<InfiniteData<PaperList>>({ queryKey: ["papers"] }, (old) =>
    old?.pages
      ? {
          ...old,
          pages: old.pages.map((pg) => ({
            ...pg,
            items: pg.items.map((it) => (it.id === id ? { ...it, ...fields } : it)),
          })),
        }
      : old,
  );
  qc.setQueriesData<Brief | null>({ queryKey: ["brief"] }, (old) =>
    old?.items
      ? {
          ...old,
          items: old.items.map((it) => (it.paper.id === id ? { ...it, paper: { ...it.paper, ...fields } } : it)),
        }
      : old,
  );
  if (fields.status) {
    const status = fields.status;
    qc.setQueriesData<DiscoverResponse>({ queryKey: ["discover-feed"] }, (old) =>
      old?.results
        ? {
            ...old,
            results: old.results.map((r) =>
              r.paper_id === id ? { ...r, status, in_library: status !== "inbox" } : r,
            ),
          }
        : old,
    );
  }
}

/** Write a fresh PaperDetail from the server into every cache. */
export function storePaper(qc: QueryClient, paper: PaperDetail): void {
  qc.setQueryData(qk.paper(paper.id), paper);
  patchPaperEverywhere(qc, paper.id, summaryOf(paper));
}

/** Mark list-ish caches stale without refetching now (rows stay put until the next visit). */
function markListsStale(qc: QueryClient): void {
  qc.invalidateQueries({ queryKey: ["papers"], refetchType: "none" });
  qc.invalidateQueries({ queryKey: qk.tags, refetchType: "none" });
  qc.invalidateQueries({ queryKey: qk.status });
}

// ---------------------------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------------------------
/**
 * PATCH a paper with an optimistic update everywhere it is cached. On error only the fields this
 * mutation changed (and no later one changed again) go back to their previous values.
 */
export function usePatchPaper() {
  const qc = useQueryClient();
  const toast = useToast();
  return useMutation({
    mutationFn: ({ id, patch }: { id: string; patch: PaperPatch; quiet?: boolean }) => api.patchPaper(id, patch),
    onMutate: async ({ id, patch }) => {
      await cancelPaperQueries(qc);
      const fields = fieldsFromPatch(patch);
      const keys = Object.keys(fields);
      const cached = findCachedPaper(qc, id);
      const prev = cached ? pick(cached, keys) : null;
      const claim = claimFields(id, keys);
      patchPaperEverywhere(qc, id, fields);
      return { keys, prev, claim };
    },
    onError: (err, { id }, ctx) => {
      if (ctx) {
        const owned = releaseFields(id, ctx.keys, ctx.claim);
        if (ctx.prev && owned.length) patchPaperEverywhere(qc, id, pick(ctx.prev, owned));
        // The detail refetches if it is on screen; list rows keep their place until the next visit.
        qc.invalidateQueries({ queryKey: qk.paper(id) });
        markListsStale(qc);
      }
      toast.error(`Couldn't update paper: ${err.message}`);
    },
    onSuccess: (paper, { id }, ctx) => {
      if (ctx) releaseFields(id, ctx.keys, ctx.claim);
      storePaper(qc, paper);
      markListsStale(qc);
    },
  });
}

const briefItemScope = (itemId: number) => `brief-item:${itemId}`;

function setBriefItemFeedback(qc: QueryClient, itemId: number, feedback: Feedback | null): void {
  qc.setQueriesData<Brief | null>({ queryKey: ["brief"] }, (old) =>
    old?.items ? { ...old, items: old.items.map((it) => (it.id === itemId ? { ...it, feedback } : it)) } : old,
  );
}

/** Brief feedback (up/down/saved/dismissed, or null to clear) with optimistic update. */
export function useBriefFeedback() {
  const qc = useQueryClient();
  const toast = useToast();
  return useMutation({
    mutationFn: ({ item, feedback }: { item: BriefItem; feedback: Feedback | null }) =>
      api.feedback(item.id, feedback),
    onMutate: async ({ item, feedback }) => {
      await cancelPaperQueries(qc);
      const prevFeedback = item.feedback;
      const feedbackClaim = claimFields(briefItemScope(item.id), ["feedback"]);
      setBriefItemFeedback(qc, item.id, feedback);
      let status: { prev: PaperStatus; claim: number } | null = null;
      if (item.paper.status === "inbox" && (feedback === "saved" || feedback === "dismissed")) {
        status = { prev: item.paper.status, claim: claimFields(item.paper.id, ["status"]) };
        patchPaperEverywhere(qc, item.paper.id, {
          status: feedback === "saved" ? "to_read" : "archived",
        });
      }
      return { prevFeedback, feedbackClaim, status };
    },
    onError: (err, { item }, ctx) => {
      // Undo only this item's feedback and this paper's status, unless a later click changed them.
      if (ctx) {
        if (releaseFields(briefItemScope(item.id), ["feedback"], ctx.feedbackClaim).length) {
          setBriefItemFeedback(qc, item.id, ctx.prevFeedback);
        }
        if (ctx.status && releaseFields(item.paper.id, ["status"], ctx.status.claim).length) {
          patchPaperEverywhere(qc, item.paper.id, { status: ctx.status.prev });
        }
      }
      toast.error(`Couldn't record feedback: ${err.message}`);
    },
    onSuccess: (updated, { item }, ctx) => {
      if (ctx) {
        releaseFields(briefItemScope(item.id), ["feedback"], ctx.feedbackClaim);
        if (ctx.status) releaseFields(item.paper.id, ["status"], ctx.status.claim);
      }
      qc.setQueriesData<Brief | null>({ queryKey: ["brief"] }, (old) =>
        old?.items ? { ...old, items: old.items.map((it) => (it.id === updated.id ? updated : it)) } : old,
      );
      patchPaperEverywhere(qc, updated.paper.id, updated.paper);
      qc.invalidateQueries({ queryKey: qk.paper(updated.paper.id), refetchType: "none" });
      markListsStale(qc);
    },
  });
}

// ---------------------------------------------------------------------------------------------
// Research projects
// ---------------------------------------------------------------------------------------------
export const ROLE_TEXT: Record<ProjectRole, string> = { cite: "citation", related: "related reading" };

/** After a project changed on the server: store it and mark everything derived from it stale. */
export function storeProject(qc: QueryClient, project: Project, paperIds: string[] = []): void {
  qc.setQueryData(qk.project(project.id), project);
  qc.invalidateQueries({ queryKey: qk.projects });
  qc.invalidateQueries({ queryKey: qk.projectSuggestions(project.id) });
  // Paper drawers show project chips; library lists can be filtered by project.
  for (const id of paperIds) qc.invalidateQueries({ queryKey: qk.paper(id) });
  qc.invalidateQueries({ queryKey: ["papers"], refetchType: "none" });
}

/** Add papers to a project (from the drawer, the library bulk bar, brief cards, suggestions…). */
export function useAddToProject() {
  const qc = useQueryClient();
  const toast = useToast();
  const navigate = useNavigate();
  return useMutation({
    mutationFn: ({ projectId, paperIds, role }: { projectId: number; paperIds: string[]; role: ProjectRole; quiet?: boolean }) =>
      api.addProjectPapers(projectId, { paper_ids: paperIds, role }),
    onSuccess: (project, { paperIds, role, quiet }) => {
      storeProject(qc, project, paperIds);
      if (quiet) return;
      const what = paperIds.length === 1 ? "Added" : `Added ${paperIds.length} papers`;
      toast.success(`${what} to ${project.name} as ${ROLE_TEXT[role]}`, {
        label: "Open",
        onClick: () => navigate(`/projects/${project.id}`),
      });
    },
    onError: (err) => toast.error(`Couldn't add to project: ${err.message}`),
  });
}

/** Remove one paper from a project (204); refreshes the project and the paper. */
export function useRemoveFromProject() {
  const qc = useQueryClient();
  const toast = useToast();
  return useMutation({
    mutationFn: ({ projectId, paperId }: { projectId: number; paperId: string }) =>
      api.removeProjectPaper(projectId, paperId),
    onSuccess: (_r, { projectId, paperId }) => {
      qc.invalidateQueries({ queryKey: qk.project(projectId) });
      qc.invalidateQueries({ queryKey: qk.projects });
      qc.invalidateQueries({ queryKey: qk.projectSuggestions(projectId) });
      qc.invalidateQueries({ queryKey: qk.paper(paperId) });
      qc.invalidateQueries({ queryKey: ["papers"], refetchType: "none" });
    },
    onError: (err) => toast.error(`Couldn't remove from project: ${err.message}`),
  });
}

/** Invalidate whatever a finished background job may have changed. */
export function invalidateForJob(qc: QueryClient, kind: string): void {
  const keys: QueryKey[] = [qk.status, qk.jobs];
  if (["alphaxiv_sync", "alphaxiv_outbox", "enrich", "embed", "maintenance"].includes(kind)) {
    keys.push(["papers"], ["paper"], qk.folders, qk.tags);
  }
  if (kind === "brief") keys.push(["brief"], qk.briefs);
  if (kind.startsWith("interests")) keys.push(qk.interests);
  if (kind === "github_refresh") keys.push(qk.github, ["project"]);
  if (kind === "alphaxiv_sync") keys.push(qk.interests);
  if (kind === "zotero_sync") {
    keys.push(["papers"], ["paper"], qk.tags, qk.zotero, qk.zoteroCollections, qk.projects, ["project"]);
    // Zotero notes, annotations and attached PDFs come with it.
    keys.push(["documents"], ["document"], ["search"], qk.fulltext);
  }
  if (kind === "fulltext") keys.push(["paper"], ["paper-text"], qk.fulltext, ["search"], ["passages"]);
  if (kind === "passages_embed") keys.push(qk.fulltext, ["search"], ["passages"]);
  if (kind === "alphaxiv_notes_sync") keys.push(["paper"], ["papers"], ["search"]);
  if (kind === "sources_sync") {
    keys.push(qk.sources, ["documents"], ["document"], ["project"], ["paper"], ["search"], ["passages"]);
  }
  if (kind === "zotero_push") keys.push(qk.zotero, qk.zoteroCollections, ["project"]);
  if (kind === "bibtex_fill") keys.push(["bibtex"], ["paper"], ["project"]);
  for (const queryKey of keys) qc.invalidateQueries({ queryKey });
}
