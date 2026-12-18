/**
 * The one HTTP client for the backend API (docs/API.md). JSON in, JSON out; non-2xx responses
 * become an ApiError carrying the server's `detail` message.
 */
import type {
  AddPaperRequest,
  AppSettings,
  Brief,
  BriefItem,
  BriefSummary,
  BulkPatch,
  BulkResult,
  ClaudeStatus,
  DemoClearResult,
  DemoSeedResult,
  DiscoverRequest,
  DiscoverResponse,
  DiscoverSaveRequest,
  DocSource,
  DocSourceCreate,
  DocSourcePatch,
  Document,
  DocumentCreate,
  DocumentKind,
  DocumentList,
  DocumentPatch,
  Feedback,
  FullTextStatus,
  FolderInfo,
  GenerateBriefRequest,
  GithubConnectRequest,
  GithubDeviceStart,
  GithubProject,
  GithubStatus,
  ImportRequest,
  ImportResult,
  Interest,
  InterestCreate,
  InterestPatch,
  Job,
  JobKind,
  Me,
  Overview,
  PaperDetail,
  PaperList,
  PaperPatch,
  PaperBibtex,
  PaperBibtexUpdate,
  PaperQA,
  PaperStatus,
  PaperTextInfo,
  PaperTextPages,
  PassageList,
  Project,
  ProjectCreate,
  ProjectImportRequest,
  ProjectPaper,
  ProjectPaperPatch,
  ProjectPapersAdd,
  ProjectPatch,
  ProjectRole,
  ProjectStatus,
  ProjectSummary,
  ProjectZoteroLink,
  SearchAll,
  SearchHit,
  SearchMode,
  SettingsPatch,
  SortKey,
  SystemStatus,
  TagCount,
  ZoteroCollection,
  ZoteroConnectRequest,
  ZoteroStatus,
} from "./types";

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export function isNotFound(err: unknown): boolean {
  return err instanceof ApiError && err.status === 404;
}

type Query = Record<string, string | number | boolean | null | undefined | string[]>;

function buildUrl(path: string, query?: Query): string {
  if (!query) return path;
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === "") continue;
    if (Array.isArray(value)) {
      if (value.length) params.set(key, value.join(","));
    } else {
      params.set(key, String(value));
    }
  }
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

/** Turn FastAPI's `detail` (a string, or a list of validation errors) into one readable line. */
function detailMessage(body: unknown, fallback: string): string {
  if (!body || typeof body !== "object" || !("detail" in body)) return fallback;
  const detail = (body as { detail: unknown }).detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail)) {
    const parts = detail
      .map((d) => {
        if (!d || typeof d !== "object") return String(d);
        const e = d as { loc?: unknown[]; msg?: string };
        const field = Array.isArray(e.loc) ? e.loc.filter((x) => x !== "body").join(".") : "";
        return field ? `${field}: ${e.msg ?? "invalid"}` : (e.msg ?? "invalid");
      })
      .filter(Boolean);
    if (parts.length) return parts.join("; ");
  }
  return fallback;
}

export interface RawResponse<T> {
  data: T;
  status: number;
}

async function request<T>(
  method: string,
  path: string,
  opts: { query?: Query; body?: unknown; signal?: AbortSignal; keepalive?: boolean } = {},
): Promise<RawResponse<T>> {
  const headers: Record<string, string> = { Accept: "application/json" };
  let body: string | undefined;
  if (opts.body !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(opts.body);
  }
  let res: Response;
  try {
    res = await fetch(buildUrl(path, opts.query), {
      method,
      headers,
      body,
      signal: opts.signal,
      keepalive: opts.keepalive,
      credentials: "same-origin",
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, "Can't reach the server. Check your connection and try again.");
  }
  if (res.status === 204) return { data: undefined as T, status: res.status };
  const text = await res.text();
  let parsed: unknown = undefined;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = undefined;
    }
  }
  if (!res.ok) throw errorFor(res, parsed);
  return { data: parsed as T, status: res.status };
}

let signingIn = false;

/** RA_AUTH=token and the access-token cookie is gone or outdated: back to the sign-in page, once. */
function signInAgain(): void {
  if (signingIn) return;
  signingIn = true;
  const next = window.location.pathname + window.location.search;
  window.location.assign(`/auth/login?next=${encodeURIComponent(next)}`);
}

function errorFor(res: Response, body: unknown): ApiError {
  if (res.status === 401) signInAgain();
  const fallback =
    res.status === 401
      ? "Sign in again: this server asks for its access token."
      : res.status === 403
        ? "Access denied: this login is not allowed on this server."
        : `Request failed (${res.status} ${res.statusText || "error"})`;
  return new ApiError(res.status, detailMessage(body, fallback));
}

/** A downloadable text file from the API (e.g. a project's .bib). */
export interface TextFile {
  text: string;
  filename: string | null; // from Content-Disposition, when the server sent one
}

async function getText(path: string, query?: Query): Promise<TextFile> {
  let res: Response;
  try {
    res = await fetch(buildUrl(path, query), { headers: { Accept: "*/*" }, credentials: "same-origin" });
  } catch {
    throw new ApiError(0, "Can't reach the server. Check your connection and try again.");
  }
  const text = await res.text();
  if (!res.ok) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = undefined;
    }
    throw errorFor(res, parsed);
  }
  const cd = res.headers.get("Content-Disposition") ?? "";
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(cd);
  let filename: string | null = null;
  if (m) {
    try {
      filename = decodeURIComponent(m[1]);
    } catch {
      filename = m[1];
    }
  }
  return { text, filename };
}

async function get<T>(path: string, query?: Query, signal?: AbortSignal): Promise<T> {
  return (await request<T>("GET", path, { query, signal })).data;
}
async function post<T>(path: string, body?: unknown): Promise<T> {
  return (await request<T>("POST", path, { body })).data;
}
async function patch<T>(path: string, body: unknown, keepalive = false): Promise<T> {
  return (await request<T>("PATCH", path, { body, keepalive })).data;
}
async function put<T>(path: string, body: unknown): Promise<T> {
  return (await request<T>("PUT", path, { body })).data;
}
async function del(path: string): Promise<void> {
  await request<void>("DELETE", path);
}
/** DELETE that answers with a body (e.g. the updated Project). */
async function delJson<T>(path: string): Promise<T> {
  return (await request<T>("DELETE", path)).data;
}

/** Paper ids may contain "/" (old arXiv ids) or ":" — always encode them as one path segment. */
export const encId = (id: string) => encodeURIComponent(id);

export interface PaperQuery {
  q?: string;
  status?: PaperStatus[] | "all";
  folder?: string;
  tag?: string;
  source?: string;
  mode?: SearchMode;
  project?: number; // only papers in this research project
  sort?: SortKey;
  order?: "asc" | "desc";
  limit?: number;
  offset?: number;
}

export interface PassageQuery {
  q: string;
  paper?: string; // only this paper's full text
  document?: number; // only this document
  project?: number;
  kind?: "paper" | "document";
  limit?: number; // ≤ 50
  offset?: number;
}

export interface DocumentQuery {
  q?: string;
  kind?: DocumentKind;
  project?: number;
  source?: number;
  limit?: number; // ≤ 200
  offset?: number;
}

/** "owner/repo" → "/owner/repo" path segments, each encoded. */
const repoPath = (fullName: string) =>
  fullName
    .split("/")
    .map((s) => encodeURIComponent(s))
    .join("/");

export const projectBibtexPath = (id: number, role?: ProjectRole) =>
  buildUrl(`/api/projects/${id}/bibtex`, { role });

export const api = {
  // system
  me: () => get<Me>("/api/me"),
  status: () => get<SystemStatus>("/api/status"),
  settings: () => get<AppSettings>("/api/settings"),
  updateSettings: (p: SettingsPatch) => put<AppSettings>("/api/settings", p),
  jobs: (q: { limit?: number; kind?: string; status?: string } = {}) => get<Job[]>("/api/jobs", q),
  job: (id: number) => get<Job>(`/api/jobs/${id}`),
  runJob: (kind: JobKind) => post<Job>(`/api/jobs/${kind}`),
  checkClaude: () => post<ClaudeStatus>("/api/claude/check"),
  seedDemo: () => post<DemoSeedResult>("/api/demo/seed"),
  clearDemo: () => post<DemoClearResult>("/api/demo/clear"),

  // papers
  papers: (q: PaperQuery, signal?: AbortSignal) => get<PaperList>("/api/papers", { ...q }, signal),
  addPaper: async (req: AddPaperRequest) => {
    const r = await request<PaperDetail>("POST", "/api/papers", { body: req });
    return { paper: r.data, created: r.status === 201 };
  },
  bulk: (req: BulkPatch) => post<BulkResult>("/api/papers/bulk", req),
  importRefs: (req: ImportRequest) => post<ImportResult>("/api/import", req),
  tags: () => get<TagCount[]>("/api/tags"),
  folders: () => get<FolderInfo[]>("/api/folders"),
  paper: (id: string) => get<PaperDetail>(`/api/papers/${encId(id)}`),
  patchPaper: (id: string, p: PaperPatch, keepalive = false) =>
    patch<PaperDetail>(`/api/papers/${encId(id)}`, p, keepalive),
  deletePaper: (id: string) => del(`/api/papers/${encId(id)}`),
  overview: (id: string, refresh = false) =>
    get<Overview>(`/api/papers/${encId(id)}/overview`, refresh ? { refresh: true } : undefined),
  ask: (id: string, question: string) => post<PaperQA>(`/api/papers/${encId(id)}/ask`, { question }),

  // full text (docs/SOURCES.md)
  /** `pages` like "3-5" (default: all). 404 when the paper has no text. */
  paperText: (id: string, pages?: string, signal?: AbortSignal) =>
    get<PaperTextPages>(`/api/papers/${encId(id)}/text`, { pages }, signal),
  /** Fetch the full text now (synchronous, up to a minute). */
  fetchPaperText: (id: string) => post<PaperTextInfo>(`/api/papers/${encId(id)}/text/fetch`),
  fulltext: () => get<FullTextStatus>("/api/fulltext"),

  // search over everything
  searchAll: (q: string, limit = 8, signal?: AbortSignal) => get<SearchAll>("/api/search", { q, limit }, signal),
  passages: (q: PassageQuery, signal?: AbortSignal) => get<PassageList>("/api/passages", { ...q }, signal),

  // documents (notes + synced files)
  documents: (q: DocumentQuery, signal?: AbortSignal) => get<DocumentList>("/api/documents", { ...q }, signal),
  document: (id: number) => get<Document>(`/api/documents/${id}`),
  createDocument: (req: DocumentCreate) => post<Document>("/api/documents", req),
  patchDocument: (id: number, p: DocumentPatch, keepalive = false) =>
    patch<Document>(`/api/documents/${id}`, p, keepalive),
  deleteDocument: (id: number) => del(`/api/documents/${id}`),

  // document sources (Google Drive folders/files, git repositories)
  sources: () => get<DocSource[]>("/api/sources"),
  createSource: (req: DocSourceCreate) => post<DocSource>("/api/sources", req),
  patchSource: (id: number, p: DocSourcePatch) => patch<DocSource>(`/api/sources/${id}`, p),
  deleteSource: (id: number) => del(`/api/sources/${id}`),
  syncSource: (id: number) => post<Job>(`/api/sources/${id}/sync`),

  // discovery
  discover: (req: DiscoverRequest) => post<DiscoverResponse>("/api/discover", req),
  discoverFeed: (kind: "hot" | "for_you", limit = 30) =>
    get<DiscoverResponse>("/api/discover/feed", { kind, limit }),
  discoverSave: (req: DiscoverSaveRequest) => post<PaperDetail>("/api/discover/save", req),

  // briefs
  briefs: (limit = 60) => get<BriefSummary[]>("/api/briefs", { limit }),
  briefToday: () => get<Brief>("/api/briefs/today"),
  brief: (date: string) => get<Brief>(`/api/briefs/${encodeURIComponent(date)}`),
  generateBrief: (req: GenerateBriefRequest) => post<Job>("/api/briefs/generate", req),
  feedback: (itemId: number, feedback: Feedback | null) =>
    post<BriefItem>(`/api/briefs/items/${itemId}/feedback`, { feedback }),

  // signals
  interests: () => get<Interest[]>("/api/interests"),
  createInterest: (req: InterestCreate) => post<Interest>("/api/interests", req),
  patchInterest: (id: number, p: InterestPatch) => patch<Interest>(`/api/interests/${id}`, p),
  deleteInterest: (id: number) => del(`/api/interests/${id}`),
  github: () => get<GithubStatus>("/api/github"),
  githubConnect: (req: GithubConnectRequest) => post<GithubStatus>("/api/github/connect", req),
  githubDeviceStart: () => post<GithubDeviceStart>("/api/github/device/start"),
  githubDisconnect: () => post<GithubStatus>("/api/github/disconnect"),
  // research projects
  projects: (status?: ProjectStatus) => get<ProjectSummary[]>("/api/projects", { status }),
  createProject: (req: ProjectCreate) => post<Project>("/api/projects", req),
  project: (id: number) => get<Project>(`/api/projects/${id}`),
  patchProject: (id: number, p: ProjectPatch, keepalive = false) => patch<Project>(`/api/projects/${id}`, p, keepalive),
  deleteProject: (id: number) => del(`/api/projects/${id}`),
  addProjectRepo: (id: number, repo: string) => post<Project>(`/api/projects/${id}/repos`, { repo }),
  removeProjectRepo: (id: number, fullName: string) =>
    delJson<Project>(`/api/projects/${id}/repos/${repoPath(fullName)}`),
  addProjectPapers: (id: number, req: ProjectPapersAdd) => post<Project>(`/api/projects/${id}/papers`, req),
  patchProjectPaper: (id: number, paperId: string, p: ProjectPaperPatch) =>
    patch<ProjectPaper>(`/api/projects/${id}/papers/${encId(paperId)}`, p),
  removeProjectPaper: (id: number, paperId: string) => del(`/api/projects/${id}/papers/${encId(paperId)}`),
  importToProject: (id: number, req: ProjectImportRequest) => post<ImportResult>(`/api/projects/${id}/import`, req),
  projectBibtex: (id: number, role?: ProjectRole) => getText(`/api/projects/${id}/bibtex`, { role }),
  projectSuggestions: (id: number, limit = 10) => get<SearchHit[]>(`/api/projects/${id}/suggestions`, { limit }),
  linkProjectZotero: (id: number, req: ProjectZoteroLink) => post<Project>(`/api/projects/${id}/zotero`, req),
  unlinkProjectZotero: (id: number) => delJson<Project>(`/api/projects/${id}/zotero`),

  // BibTeX
  paperBibtex: (id: string) => get<PaperBibtex>(`/api/papers/${encId(id)}/bibtex`),
  putPaperBibtex: (id: string, req: PaperBibtexUpdate) => put<PaperBibtex>(`/api/papers/${encId(id)}/bibtex`, req),
  refreshPaperBibtex: (id: string) => post<PaperBibtex>(`/api/papers/${encId(id)}/bibtex/refresh`),

  // Zotero
  zotero: () => get<ZoteroStatus>("/api/zotero"),
  zoteroConnect: (req: ZoteroConnectRequest) => post<ZoteroStatus>("/api/zotero/connect", req),
  zoteroDisconnect: () => post<ZoteroStatus>("/api/zotero/disconnect"),
  zoteroCollections: () => get<ZoteroCollection[]>("/api/zotero/collections"),

  patchGithubProject: (fullName: string, included: boolean) => {
    const [owner, repo] = fullName.split("/");
    return patch<GithubProject>(
      `/api/github/projects/${encodeURIComponent(owner)}/${encodeURIComponent(repo ?? "")}`,
      { included },
    );
  },
};
