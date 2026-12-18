/**
 * API data shapes. Mirrors backend/research_assist/models.py one-to-one; keep them in sync.
 * Fields with a server-side default are non-optional here (the server always serialises them).
 */

export type PaperStatus = "inbox" | "to_read" | "reading" | "done" | "archived";
export type PaperSource = "alphaxiv" | "import" | "brief" | "discover" | "manual";
export type BriefSection = "focus" | "skim" | "new";
export type Feedback = "up" | "down" | "saved" | "dismissed";
export type JobStatus = "queued" | "running" | "succeeded" | "failed";
export type SearchMode = "hybrid" | "keyword" | "semantic";

// ---------------------------------------------------------------------------------------------
// Papers
// ---------------------------------------------------------------------------------------------
export interface FolderRef {
  folder_id: string;
  name: string;
  type: string;
}

export interface PaperSummary {
  id: string;
  arxiv_id: string | null;
  title: string;
  authors: string[];
  abstract: string;
  published_date: string | null;
  categories: string[];
  url: string | null;
  pdf_url: string | null;
  source: PaperSource;
  status: PaperStatus;
  priority: number; // 0 none .. 3 high
  rating: number | null;
  tags: string[];
  folders: FolderRef[];
  in_alphaxiv: boolean;
  has_notes: boolean;
  est_minutes: number | null;
  venue: string | null; // published venue when known (DBLP / Zotero)
  cite_key: string | null; // BibTeX key once assigned (stable)
  added_at: string;
  status_changed_at: string;
}

export interface PaperEvent {
  kind: string;
  from_value: string | null;
  to_value: string | null;
  origin: string;
  at: string;
}

export interface PaperQA {
  id: number;
  question: string;
  answer_md: string | null;
  status: "running" | "ready" | "failed";
  error: string | null;
  created_at: string;
}

export interface PaperBriefMention {
  brief_date: string;
  section: BriefSection;
  reason: string;
  feedback: Feedback | null;
}

export interface PaperDetail extends PaperSummary {
  notes: string;
  orgs: string[];
  overview: string | null;
  overview_fetched_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  events: PaperEvent[];
  qa: PaperQA[];
  brief_mentions: PaperBriefMention[];
  projects: PaperProjectRef[]; // research projects this paper belongs to
  doi: string | null;
  zotero_key: string | null; // Zotero item key when mirrored from/to Zotero
  zotero_url: string | null; // https://www.zotero.org/<username>/items/<key>
  annotations: PaperAnnotation[]; // Zotero / alphaXiv highlights and notes, in reading order
  full_text: PaperTextInfo | null; // null until the fulltext job has tried this paper
  documents: DocumentRef[]; // notes / documents about or citing this paper
}

/** A highlight or note the user made on the paper in Zotero or alphaXiv (docs/SOURCES.md). */
export interface PaperAnnotation {
  id: number;
  source: AnnotationSource;
  kind: "note" | "highlight";
  text: string; // highlighted passage, or the note itself
  comment: string; // the user's note on a highlight
  color: string | null; // '#ffd400'
  location: string | null; // 'p. 4', 'abstract', 'overview'
  created_at: string | null;
  updated_at: string | null;
}

export type AnnotationSource = "zotero" | "alphaxiv";
export type FullTextState = "ready" | "failed" | "unavailable";

/** Whether the paper's full text is indexed (fulltext job). */
export interface PaperTextInfo {
  status: FullTextState;
  source: string | null; // arxiv|zotero
  pages: number | null;
  chars: number | null;
  error: string | null;
  fetched_at: string;
}

export interface PaperProjectRef {
  id: number;
  name: string;
  role: ProjectRole;
}

export interface SearchHit extends PaperSummary {
  score: number | null;
  snippet: string | null;
}

export interface PaperList {
  items: SearchHit[];
  total: number;
}

export interface PaperPatch {
  status?: PaperStatus | null;
  priority?: number | null;
  rating?: number | null; // 0 clears
  tags?: string[] | null;
  notes?: string | null;
  est_minutes?: number | null;
}

export interface BulkPatch {
  ids: string[];
  patch: PaperPatch;
  add_tags?: string[];
  remove_tags?: string[];
}

export interface BulkResult {
  updated: number;
}

export interface AddPaperRequest {
  ref: string;
  status?: PaperStatus;
  priority?: number;
  tags?: string[];
  push_to_alphaxiv?: boolean;
}

export interface ImportRequest {
  text: string;
  status?: PaperStatus;
  tags?: string[];
  push_to_alphaxiv?: boolean;
}

export interface ImportUnresolved {
  line: string;
  reason: string;
}

export interface ImportResult {
  added: PaperSummary[];
  existing: PaperSummary[];
  unresolved: ImportUnresolved[];
}

export interface TagCount {
  tag: string;
  count: number;
}

export interface FolderInfo {
  folder_id: string;
  name: string;
  type: string;
  paper_count: number;
}

export interface Overview {
  paper_id: string;
  markdown: string;
  fetched_at: string;
}

export interface AskRequest {
  question: string;
}

// ---------------------------------------------------------------------------------------------
// Discovery
// ---------------------------------------------------------------------------------------------
export interface DiscoverResult {
  arxiv_id: string | null;
  paper_id: string;
  title: string;
  url: string;
  published_date: string | null;
  orgs: string[];
  votes: number | null;
  views: number | null;
  snippet: string;
  authors: string[];
  in_library: boolean;
  status: PaperStatus | null;
}

export type DiscoverPrioritize = "default" | "recency" | "historical" | "popular";

export interface DiscoverRequest {
  question: string;
  keywords?: string[];
  prioritize?: DiscoverPrioritize;
}

export interface DiscoverResponse {
  results: DiscoverResult[];
  cached: boolean;
}

export interface DiscoverSaveRequest {
  arxiv_id: string;
  status?: PaperStatus;
  push_to_alphaxiv?: boolean;
}

// ---------------------------------------------------------------------------------------------
// Briefs
// ---------------------------------------------------------------------------------------------
export interface BriefItem {
  id: number;
  section: BriefSection;
  rank: number;
  reason: string;
  takeaways: string[];
  connects_to: string[];
  est_minutes: number | null;
  feedback: Feedback | null;
  paper: PaperSummary;
}

export type BriefStatus = "running" | "ready" | "failed";

export interface Brief {
  id: number;
  date: string;
  status: BriefStatus;
  kind: "ai" | "fallback";
  headline: string | null;
  intro_md: string | null;
  nudges: string[];
  items: BriefItem[];
  model: string | null;
  error: string | null;
  cost_usd: number | null;
  duration_ms: number | null;
  job_id: number | null;
  created_at: string;
  finished_at: string | null;
}

export interface BriefSummary {
  id: number;
  date: string;
  status: BriefStatus;
  kind: "ai" | "fallback";
  headline: string | null;
  item_count: number;
  created_at: string;
}

export interface GenerateBriefRequest {
  date?: string | null;
  force?: boolean;
}

export interface FeedbackRequest {
  feedback: Feedback | null;
}

// ---------------------------------------------------------------------------------------------
// Interests & GitHub
// ---------------------------------------------------------------------------------------------
export type InterestSource = "library" | "github" | "manual" | "suggested";

export interface Interest {
  id: number;
  label: string;
  description: string;
  keywords: string[];
  weight: number;
  source: InterestSource;
  active: boolean;
  rationale: string | null;
  created_at: string;
  updated_at: string;
}

export interface InterestCreate {
  label: string;
  description?: string;
  keywords?: string[];
  weight?: number;
  active?: boolean;
}

export interface InterestPatch {
  label?: string | null;
  description?: string | null;
  keywords?: string[] | null;
  weight?: number | null;
  active?: boolean | null;
}

export interface GithubActivity {
  kind: string;
  text: string;
  at: string | null;
}

export interface GithubProject {
  full_name: string;
  description: string;
  language: string | null;
  topics: string[];
  html_url: string;
  private: boolean;
  is_starred_only: boolean;
  pushed_at: string | null;
  last_activity_at: string | null;
  activity: GithubActivity[];
  summary: string | null;
  keywords: string[];
  included: boolean;
  updated_at: string;
}

export type GithubMode = "gh_cli" | "pat" | "oauth";

export interface GithubStatus {
  connected: boolean;
  mode: GithubMode | null;
  login: string | null;
  available_modes: Record<string, boolean>;
  gh_cli_login: string | null;
  last_refresh_at: string | null;
  focus_summary: string | null;
  last_error: string | null; // why the connection dropped / last refresh failed (null when fine)
  projects: GithubProject[];
}

export interface GithubConnectRequest {
  mode: "gh_cli" | "pat";
  token?: string | null;
}

export interface GithubDeviceStart {
  user_code: string;
  verification_uri: string;
  expires_in: number;
  interval: number;
}

export interface GithubProjectPatch {
  included: boolean;
}

// ---------------------------------------------------------------------------------------------
// Settings, status, jobs
// ---------------------------------------------------------------------------------------------
export interface AppSettings {
  timezone: string;
  brief_enabled: boolean;
  brief_time: string;
  brief_model: string;
  bridge_model: string;
  qa_model: string;
  brief_new_count: number;
  brief_skim_count: number;
  sync_interval_hours: number;
  alphaxiv_two_way_sync: boolean;
  github_lookback_days: number;
  github_include_private: boolean;
  semantic_search: boolean;
  allowed_logins: string[];
}

export type SettingsPatch = { [K in keyof AppSettings]?: AppSettings[K] | null };

export interface Job {
  id: number;
  kind: string;
  status: JobStatus;
  trigger: string;
  args: Record<string, unknown>;
  progress: string | null;
  log: string;
  result: unknown;
  error: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface AlphaxivStatus {
  last_sync_at: string | null;
  last_sync_status: JobStatus | null;
  last_sync_error: string | null;
  paper_count: number;
  folder_count: number;
  pending_outbox: number;
  failed_outbox: number;
}

export interface SystemStatus {
  version: string;
  now: string;
  timezone: string;
  timezone_auto: boolean; // no zone chosen yet: the app adopts the browser's (Layout)
  library_count: number;
  inbox_count: number;
  alphaxiv: AlphaxivStatus;
  github_connected: boolean;
  github_login: string | null;
  brief_today: "none" | "running" | "ready" | "failed";
  next_brief_at: string | null;
  embeddings_indexed: number;
  embeddings_model: string | null;
  jobs_running: Job[];
  claude_available: boolean;
  claude: ClaudeStatus | null;
  auth_mode: AuthMode; // RA_AUTH: who may use this server
  in_container: boolean; // the Docker image: Settings shows `docker compose exec` commands
  demo: DemoStatus | null; // the sample library is loaded
}

/** The sample library loaded into an empty database (backend demo.py). */
export interface DemoStatus {
  papers: number;
  seeded_at: string;
}

/** What POST /api/demo/seed loaded. */
export interface DemoSeedResult {
  papers: number;
  projects: number;
  documents: number;
  interests: number;
  briefs: number;
  repos: number;
}

export interface DemoClearResult {
  papers: number;
  kept: number; // kept because alphaXiv, Zotero or one of your projects also has them
  projects: number;
  documents: number;
  briefs: number;
  interests: number;
}

/** Can the server use the agent harness for alphaXiv and the AI features? */
export interface ClaudeStatus {
  state: "missing" | "signed_out" | "no_connector" | "ready";
  detail: string | null;
  job_id: number | null; // POST /api/claude/check: the alphaXiv sync started to test the connector
}

/** RA_AUTH: this machine only, an access token, Tailscale identity, or no check (the Docker container). */
export type AuthMode = "local" | "token" | "tailscale" | "none";

export interface Me {
  login: string | null;
  name: string | null;
  profile_pic: string | null;
  via: "tailscale" | "local" | "token" | "none" | "dev";
  auth: AuthMode;
}

/** Job kinds the UI may trigger via POST /api/jobs/{kind}. */
export type JobKind =
  | "alphaxiv_sync"
  | "alphaxiv_outbox"
  | "enrich"
  | "embed"
  | "github_refresh"
  | "interests_seed"
  | "interests_suggest"
  | "brief"
  | "maintenance"
  | "zotero_sync"
  | "zotero_push"
  | "bibtex_fill"
  | "fulltext"
  | "passages_embed"
  | "alphaxiv_notes_sync"
  | "sources_sync";

export type SortKey = "relevance" | "added" | "published" | "priority" | "status_changed" | "title";

// ---------------------------------------------------------------------------------------------
// Research projects, BibTeX, Zotero (docs/PROJECTS.md)
// ---------------------------------------------------------------------------------------------
export type ProjectStatus = "active" | "paused" | "archived";
export type ProjectRole = "cite" | "related";

export interface ZoteroCollectionRef {
  key: string;
  name: string;
}

export interface ProjectSummary {
  id: number;
  name: string;
  slug: string;
  description: string;
  status: ProjectStatus;
  use_in_brief: boolean;
  paper_count: number;
  cite_count: number;
  repo_count: number;
  zotero_collection: ZoteroCollectionRef | null;
  created_at: string;
  updated_at: string;
}

export interface ProjectRepo {
  full_name: string; // "owner/repo"
  html_url: string;
  description: string;
  language: string | null;
  private: boolean;
  summary: string | null; // from github_projects when tracked
  last_activity_at: string | null;
  tracked: boolean; // present in github_projects (GitHub refresh has data for it)
}

export interface ProjectPaper {
  paper: PaperSummary;
  role: ProjectRole;
  note: string;
  added_at: string;
  cite_key: string | null;
}

export interface Project extends ProjectSummary {
  repos: ProjectRepo[];
  papers: ProjectPaper[]; // cite first, then related; newest first within a role
  documents: DocumentSummary[]; // notes and synced documents of the project, newest first
}

export interface ProjectCreate {
  name: string;
  description?: string;
  repos?: string[]; // "owner/repo" or github.com URLs
  status?: ProjectStatus;
}

export interface ProjectPatch {
  name?: string | null;
  description?: string | null;
  status?: ProjectStatus | null;
  use_in_brief?: boolean | null;
}

export interface ProjectRepoAdd {
  repo: string;
}

export interface ProjectPapersAdd {
  paper_ids: string[];
  role?: ProjectRole;
}

export interface ProjectPaperPatch {
  role?: ProjectRole | null;
  note?: string | null;
}

export interface ProjectImportRequest {
  text: string; // ids / URLs / titles / BibTeX
  role?: ProjectRole;
  status?: PaperStatus; // reading status for papers new to the library
  push_to_alphaxiv?: boolean;
}

export type BibtexSource = "dblp" | "arxiv" | "generated" | "imported" | "zotero" | "user";

export interface PaperBibtex {
  paper_id: string;
  cite_key: string;
  bibtex: string;
  source: BibtexSource | string;
  venue: string | null;
  doi: string | null;
}

export interface PaperBibtexUpdate {
  bibtex?: string | null; // full entry; its key is rewritten to cite_key
  cite_key?: string | null;
}

export interface ZoteroStatus {
  connected: boolean;
  username: string | null;
  user_id: number | null;
  can_write: boolean;
  default_status: PaperStatus;
  last_sync_at: string | null;
  last_sync_status: JobStatus | null;
  last_error: string | null;
  item_count: number; // mirrored top-level items
  collection_count: number;
  pending_push: number;
  failed_push: number;
}

export interface ZoteroConnectRequest {
  api_key: string;
  default_status?: "to_read" | "done";
}

export interface ZoteroCollection {
  key: string;
  name: string;
  parent_key: string | null;
  item_count: number;
  project_id: number | null; // project linked to this collection
}

export interface ProjectZoteroLink {
  collection_key?: string | null; // link an existing collection ...
  create?: boolean; // ... or create one named after the project (needs write access)
}

// ---------------------------------------------------------------------------------------------
// Documents, sources, full text, passages (docs/SOURCES.md)
// ---------------------------------------------------------------------------------------------
export type DocumentKind = "note" | "gdoc" | "latex" | "file" | "zotero_note";
export type DocumentFormat = "markdown" | "text" | "latex" | "bibtex";
export type DocSourceKind = "gdrive" | "git";
export type DocumentRelation = "about" | "cites";

export interface ProjectRef {
  id: number;
  name: string;
}

export interface DocumentRef {
  id: number;
  kind: DocumentKind;
  title: string;
  relation: DocumentRelation | null; // set when listed under a paper
}

export interface DocSourceRef {
  id: number;
  kind: DocSourceKind;
  name: string;
}

export interface DocumentSummary {
  id: number;
  kind: DocumentKind;
  title: string;
  format: DocumentFormat;
  url: string | null; // the original (Google Doc, GitHub file, Zotero note)
  project: ProjectRef | null;
  source: DocSourceRef | null;
  origin: string; // who wrote it: ui|mcp, or where it came from: gdrive|git|zotero
  excerpt: string; // first ~300 characters of the body
  chars: number;
  paper_count: number;
  editable: boolean; // notes are editable; synced documents are read-only here
  created_at: string;
  updated_at: string;
  modified_at: string | null; // the source's own modification time
}

export interface DocumentPaper {
  paper: PaperSummary;
  relation: DocumentRelation;
}

export interface Document extends DocumentSummary {
  body: string;
  papers: DocumentPaper[];
}

export interface DocumentCreate {
  title: string;
  body?: string;
  project_id?: number | null;
  paper_ids?: string[]; // papers the note is about
}

export interface DocumentPatch {
  title?: string | null;
  body?: string | null;
  project_id?: number | null; // send null explicitly to detach from the project
  paper_ids?: string[] | null;
}

export interface DocumentList {
  items: DocumentSummary[];
  total: number;
}

export interface DocSource {
  id: number;
  kind: DocSourceKind;
  ref: string; // Drive folder/file id, or git URL
  name: string;
  url: string | null; // web page of the folder / file / repository
  project: ProjectRef | null;
  options: Record<string, unknown>; // gdrive {is_folder}; git {branch, include}
  enabled: boolean;
  has_token: boolean; // a git token is stored (never returned)
  document_count: number;
  last_sync_at: string | null;
  last_status: JobStatus | null;
  last_error: string | null;
  created_at: string;
}

export interface DocSourceCreate {
  kind: DocSourceKind;
  ref: string; // Drive link or id; git URL (github.com, Overleaf, ...)
  name?: string | null;
  project_id?: number | null;
  token?: string | null; // git only (Overleaf git token)
  branch?: string | null;
  include?: string[] | null; // git: globs of files to pull (default *.tex, *.bib, *.md, *.txt)
}

export interface DocSourcePatch {
  name?: string | null;
  project_id?: number | null; // send null explicitly to detach
  enabled?: boolean | null;
  token?: string | null; // "" removes the stored token
  branch?: string | null;
  include?: string[] | null;
}

/** A chunk of a paper's full text or of a document that matched a passage search. */
export interface Passage {
  chunk_id: number;
  paper: PaperSummary | null;
  document: DocumentSummary | null;
  page: number | null; // 1-based PDF page (papers)
  text: string; // the whole chunk
  snippet: string | null; // keyword matches marked <mark>…</mark> (HTML-escaped otherwise)
  score: number | null;
}

export interface PassageList {
  items: Passage[];
  total: number;
}

export interface SearchAll {
  papers: SearchHit[];
  passages: Passage[];
  documents: DocumentSummary[];
}

export interface PageText {
  page: number;
  text: string;
}

export interface PaperTextPages {
  paper_id: string;
  total_pages: number;
  pages: PageText[];
}

export interface FullTextStatus {
  eligible: number; // library papers (not inbox) that could have a full text
  ready: number;
  failed: number;
  unavailable: number;
  pending: number; // eligible papers not tried yet
  sample_due: number; // sample-library papers due: only "Fetch missing full texts" (a run started by hand) fetches them
  chunks: number;
  embedded: number; // chunks with a semantic vector
}
