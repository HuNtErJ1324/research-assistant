"""API data shapes (the contract between backend modules and the frontend).

docs/API.md documents every endpoint in terms of these models; frontend/src/api/types.ts mirrors
them. Change a shape here only together with both of those.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

PaperStatus = Literal["inbox", "to_read", "reading", "done", "archived"]
PaperSource = Literal["alphaxiv", "import", "brief", "discover", "manual"]
BriefSection = Literal["focus", "skim", "new"]
Feedback = Literal["up", "down", "saved", "dismissed"]
JobStatus = Literal["queued", "running", "succeeded", "failed"]
SearchMode = Literal["hybrid", "keyword", "semantic"]
AuthMode = Literal["local", "token", "tailscale", "none"]


# ------------------------------------------------------------------------------------------------
# Papers
# ------------------------------------------------------------------------------------------------
class FolderRef(BaseModel):
    folder_id: str
    name: str
    type: str


class PaperSummary(BaseModel):
    """A paper as shown in lists and search results."""

    id: str
    arxiv_id: str | None = None
    title: str
    authors: list[str] = []
    abstract: str = ""                 # full abstract (lists truncate client-side)
    published_date: str | None = None
    categories: list[str] = []
    url: str | None = None             # landing page (alphaXiv abs page for arXiv papers)
    pdf_url: str | None = None
    source: PaperSource
    status: PaperStatus
    priority: int = 0                  # 0 none .. 3 high
    rating: int | None = None
    tags: list[str] = []
    folders: list[FolderRef] = []
    in_alphaxiv: bool = False
    has_notes: bool = False
    est_minutes: int | None = None
    venue: str | None = None           # published venue when known (DBLP / Zotero)
    cite_key: str | None = None        # BibTeX key once assigned (stable)
    added_at: str
    status_changed_at: str


class PaperEvent(BaseModel):
    kind: str
    from_value: str | None = None
    to_value: str | None = None
    origin: str
    at: str


class PaperQA(BaseModel):
    id: int
    question: str
    answer_md: str | None = None
    status: Literal["running", "ready", "failed"]
    error: str | None = None
    created_at: str


class PaperBriefMention(BaseModel):
    brief_date: str
    section: BriefSection
    reason: str
    feedback: Feedback | None = None


class PaperAnnotation(BaseModel):
    """A highlight or note the user made on the paper in Zotero or alphaXiv (docs/SOURCES.md)."""

    id: int
    source: Literal["zotero", "alphaxiv"]
    kind: Literal["note", "highlight"]
    text: str = ""                     # highlighted passage, or the note itself
    comment: str = ""                  # the user's note on a highlight
    color: str | None = None           # '#ffd400'
    location: str | None = None        # 'p. 4', 'abstract', 'overview'
    created_at: str | None = None
    updated_at: str | None = None


class PaperTextInfo(BaseModel):
    """Whether the paper's full text is indexed (fulltext job)."""

    status: Literal["ready", "failed", "unavailable"]
    source: str | None = None          # arxiv|zotero
    pages: int | None = None
    chars: int | None = None
    error: str | None = None
    fetched_at: str


class PaperDetail(PaperSummary):
    notes: str = ""
    orgs: list[str] = []
    overview: str | None = None        # cached alphaXiv AI report (markdown); null until fetched
    overview_fetched_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    events: list[PaperEvent] = []      # newest first, at most 50
    qa: list[PaperQA] = []             # newest first
    brief_mentions: list[PaperBriefMention] = []
    projects: list[PaperProjectRef] = []   # research projects this paper belongs to
    doi: str | None = None
    zotero_key: str | None = None      # Zotero item key when mirrored from/to Zotero
    zotero_url: str | None = None      # https://www.zotero.org/<username>/items/<key>
    annotations: list[PaperAnnotation] = []   # Zotero / alphaXiv highlights and notes, in reading order
    full_text: PaperTextInfo | None = None    # null until the fulltext job has tried this paper
    documents: list[DocumentRef] = []       # notes / documents about or citing this paper


class PaperProjectRef(BaseModel):
    id: int
    name: str
    role: Literal["cite", "related"]


class SearchHit(PaperSummary):
    score: float | None = None         # fused relevance score (higher is better); null when not searching
    snippet: str | None = None         # FTS snippet with <mark>…</mark> around matches (HTML-escaped otherwise)


class PaperList(BaseModel):
    items: list[SearchHit]
    total: int                         # total matches for the filters (before limit/offset)


class PaperPatch(BaseModel):
    status: PaperStatus | None = None
    priority: int | None = Field(default=None, ge=0, le=3)
    rating: int | None = Field(default=None, ge=0, le=5)   # 0 clears the rating
    tags: list[str] | None = None
    notes: str | None = None
    est_minutes: int | None = None


class BulkPatch(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    patch: PaperPatch
    add_tags: list[str] = []           # added to existing tags (applied after patch.tags)
    remove_tags: list[str] = []


class BulkResult(BaseModel):
    updated: int


class AddPaperRequest(BaseModel):
    ref: str                           # arXiv id, arXiv/alphaXiv URL, or an exact-ish title
    status: PaperStatus = "to_read"
    priority: int = Field(default=0, ge=0, le=3)
    tags: list[str] = []
    push_to_alphaxiv: bool = True      # also save to alphaXiv (two-way sync must be enabled)


class ImportRequest(BaseModel):
    text: str                          # one reference per line, or a BibTeX blob
    status: PaperStatus = "to_read"
    tags: list[str] = []
    push_to_alphaxiv: bool = True


class ImportUnresolved(BaseModel):
    line: str
    reason: str


class ImportResult(BaseModel):
    added: list[PaperSummary]
    existing: list[PaperSummary]       # already in the library (left unchanged)
    unresolved: list[ImportUnresolved]


class TagCount(BaseModel):
    tag: str
    count: int


class FolderInfo(BaseModel):
    folder_id: str
    name: str
    type: str
    paper_count: int


class Overview(BaseModel):
    paper_id: str
    markdown: str
    fetched_at: str


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=2000)


# ------------------------------------------------------------------------------------------------
# Discovery (alphaXiv search / feeds)
# ------------------------------------------------------------------------------------------------
class DiscoverResult(BaseModel):
    arxiv_id: str | None = None        # arXiv id when the result is an arXiv paper
    paper_id: str                      # canonical paper id (see migrations/001_init.sql)
    title: str
    url: str                           # alphaXiv abs page
    published_date: str | None = None
    orgs: list[str] = []
    votes: int | None = None
    views: int | None = None
    snippet: str = ""                  # abstract or abstract excerpt
    authors: list[str] = []
    in_library: bool = False           # a paper row exists with status != 'inbox'
    status: PaperStatus | None = None  # library status when the paper row exists


class DiscoverRequest(BaseModel):
    question: str = Field(min_length=2, max_length=500)
    keywords: list[str] = []           # optional; defaults to the question's salient terms
    prioritize: Literal["default", "recency", "historical", "popular"] = "default"


class DiscoverResponse(BaseModel):
    results: list[DiscoverResult]
    cached: bool = False


# ------------------------------------------------------------------------------------------------
# Briefs
# ------------------------------------------------------------------------------------------------
class BriefItem(BaseModel):
    id: int
    section: BriefSection
    rank: int
    reason: str                        # why this paper, today, for this user (markdown, 1-3 sentences)
    takeaways: list[str] = []          # key points to look for
    connects_to: list[str] = []        # interest labels / repo names it relates to
    est_minutes: int | None = None
    feedback: Feedback | None = None
    paper: PaperSummary


class Brief(BaseModel):
    id: int
    date: str
    status: Literal["running", "ready", "failed"]
    kind: Literal["ai", "fallback"] = "ai"
    headline: str | None = None
    intro_md: str | None = None
    nudges: list[str] = []
    items: list[BriefItem] = []
    model: str | None = None
    error: str | None = None
    cost_usd: float | None = None
    duration_ms: int | None = None
    job_id: int | None = None
    created_at: str
    finished_at: str | None = None


class BriefSummary(BaseModel):
    id: int
    date: str
    status: Literal["running", "ready", "failed"]
    kind: Literal["ai", "fallback"] = "ai"
    headline: str | None = None
    item_count: int
    created_at: str


class GenerateBriefRequest(BaseModel):
    date: str | None = None            # YYYY-MM-DD; default today in the configured timezone
    force: bool = False                # regenerate even if a ready brief exists


class FeedbackRequest(BaseModel):
    feedback: Feedback | None          # null clears


# ------------------------------------------------------------------------------------------------
# Interests & GitHub
# ------------------------------------------------------------------------------------------------
class Interest(BaseModel):
    id: int
    label: str
    description: str = ""
    keywords: list[str] = []
    weight: float = 0.7                # 0..1
    source: Literal["library", "github", "manual", "suggested"]
    active: bool = True
    rationale: str | None = None
    created_at: str
    updated_at: str


class InterestCreate(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    description: str = ""
    keywords: list[str] = []
    weight: float = Field(default=0.7, ge=0, le=1)
    active: bool = True


class InterestPatch(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = None
    keywords: list[str] | None = None
    weight: float | None = Field(default=None, ge=0, le=1)
    active: bool | None = None         # accepting a suggestion = PATCH {active: true}


class GithubActivity(BaseModel):
    kind: str                          # commit|pr|issue|release|create
    text: str
    at: str | None = None


class GithubProject(BaseModel):
    full_name: str
    description: str = ""
    language: str | None = None
    topics: list[str] = []
    html_url: str
    private: bool = False
    is_starred_only: bool = False
    pushed_at: str | None = None
    last_activity_at: str | None = None
    activity: list[GithubActivity] = []
    summary: str | None = None
    keywords: list[str] = []
    included: bool = True
    updated_at: str


class GithubStatus(BaseModel):
    connected: bool
    mode: Literal["gh_cli", "pat", "oauth"] | None = None
    login: str | None = None
    available_modes: dict[str, bool]   # {"gh_cli": bool, "pat": true, "oauth": bool}
    gh_cli_login: str | None = None    # login of the server's gh CLI, if it is signed in
    last_refresh_at: str | None = None
    focus_summary: str | None = None   # LLM paragraph: what the user is working on right now
    last_error: str | None = None      # why the connection dropped / last refresh failed (null when fine)
    projects: list[GithubProject] = []


class GithubConnectRequest(BaseModel):
    mode: Literal["gh_cli", "pat"]
    token: str | None = None           # required for mode='pat'


class GithubDeviceStart(BaseModel):
    user_code: str
    verification_uri: str
    expires_in: int
    interval: int


class GithubProjectPatch(BaseModel):
    included: bool


# ------------------------------------------------------------------------------------------------
# Settings, status, jobs
# ------------------------------------------------------------------------------------------------
class AppSettings(BaseModel):
    """User-editable settings (stored as JSON in the settings table; unknown keys are ignored)."""

    timezone: str = "UTC"              # default: config.timezone (RA_TIMEZONE / TZ / this machine's zone)
    brief_enabled: bool = True
    brief_time: str = "07:00"          # HH:MM, local time in `timezone`
    brief_model: str = "sonnet"        # model alias/id the harness uses for the brief agent
    bridge_model: str = "haiku"        # model that relays plain alphaXiv tool calls
    qa_model: str = "sonnet"           # model for "Ask this paper"
    brief_new_count: int = Field(default=5, ge=0, le=15)     # new papers per brief
    brief_skim_count: int = Field(default=3, ge=0, le=6)     # quick reads per brief
    sync_interval_hours: int = Field(default=6, ge=1, le=48)
    alphaxiv_two_way_sync: bool = True # push local status changes / additions back to alphaXiv
    github_lookback_days: int = Field(default=30, ge=3, le=180)
    github_include_private: bool = True
    semantic_search: bool = True
    allowed_logins: list[str] = []     # Tailscale logins allowed in besides this node's owner (always allowed)


class SettingsPatch(BaseModel):
    timezone: str | None = None
    brief_enabled: bool | None = None
    brief_time: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    brief_model: str | None = None
    bridge_model: str | None = None
    qa_model: str | None = None
    brief_new_count: int | None = Field(default=None, ge=0, le=15)
    brief_skim_count: int | None = Field(default=None, ge=0, le=6)
    sync_interval_hours: int | None = Field(default=None, ge=1, le=48)
    alphaxiv_two_way_sync: bool | None = None
    github_lookback_days: int | None = Field(default=None, ge=3, le=180)
    github_include_private: bool | None = None
    semantic_search: bool | None = None
    allowed_logins: list[str] | None = None


class Job(BaseModel):
    id: int
    kind: str
    status: JobStatus
    trigger: str
    args: dict[str, Any] = {}
    progress: str | None = None
    log: str = ""
    result: Any | None = None
    error: str | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None


class AlphaxivStatus(BaseModel):
    last_sync_at: str | None = None
    last_sync_status: JobStatus | None = None
    last_sync_error: str | None = None
    paper_count: int = 0               # papers present in alphaXiv at last sync
    folder_count: int = 0
    pending_outbox: int = 0
    failed_outbox: int = 0


class ClaudeStatus(BaseModel):
    """Can this server run the agent harness for alphaXiv and the AI features? (claude_cli.connection_state)"""

    state: Literal["missing", "signed_out", "no_connector", "ready"]
    detail: str | None = None          # what's wrong, for every state but ready
    job_id: int | None = None          # POST /api/claude/check: the alphaXiv sync it started to test the connector


class DemoStatus(BaseModel):
    """The sample library (demo.py), while it is loaded."""
    papers: int                        # sample papers still in the library
    seeded_at: str


class DemoSeedResult(BaseModel):
    """What POST /api/demo/seed loaded."""
    papers: int
    projects: int
    documents: int
    interests: int
    briefs: int
    repos: int


class DemoClearResult(BaseModel):
    papers: int                        # sample papers removed
    kept: int                          # sample papers kept because alphaXiv, Zotero or your projects have them
    projects: int
    documents: int
    briefs: int
    interests: int


class SystemStatus(BaseModel):
    version: str
    now: str
    timezone: str
    timezone_auto: bool = False        # no zone chosen yet (Settings / RA_TIMEZONE / TZ): the UI may send the browser's
    library_count: int                 # papers with status != 'inbox'
    inbox_count: int
    alphaxiv: AlphaxivStatus
    github_connected: bool
    github_login: str | None = None
    brief_today: Literal["none", "running", "ready", "failed"]
    next_brief_at: str | None = None
    embeddings_indexed: int
    embeddings_model: str | None = None
    jobs_running: list[Job] = []
    claude_available: bool
    claude: ClaudeStatus | None = None
    auth_mode: AuthMode = "local"      # RA_AUTH: who may use this server (docs/ARCHITECTURE.md "Auth")
    in_container: bool = False         # the Docker image (Settings shows `docker compose exec` commands)
    demo: DemoStatus | None = None     # the sample library is loaded (the UI shows a banner to remove it)


class Me(BaseModel):
    login: str | None                  # Tailscale login, or null for local requests
    name: str | None = None
    profile_pic: str | None = None
    # how this request got in: Tailscale identity, this machine (loopback), the access token, no check
    # (RA_AUTH=none), or RA_DEV_NO_AUTH
    via: Literal["tailscale", "local", "token", "none", "dev"]
    auth: AuthMode = "local"           # the server's RA_AUTH mode


# ------------------------------------------------------------------------------------------------
# Research projects, BibTeX, Zotero (docs/PROJECTS.md)
# ------------------------------------------------------------------------------------------------
ProjectStatus = Literal["active", "paused", "archived"]
ProjectRole = Literal["cite", "related"]


class ZoteroCollectionRef(BaseModel):
    key: str
    name: str


class ProjectSummary(BaseModel):
    id: int
    name: str
    slug: str
    description: str = ""
    status: ProjectStatus = "active"
    use_in_brief: bool = True
    paper_count: int = 0
    cite_count: int = 0
    repo_count: int = 0
    zotero_collection: ZoteroCollectionRef | None = None
    created_at: str
    updated_at: str


class ProjectRepo(BaseModel):
    full_name: str                     # "owner/repo"
    html_url: str
    description: str = ""
    language: str | None = None
    private: bool = False
    summary: str | None = None         # from github_projects when tracked
    last_activity_at: str | None = None
    tracked: bool = False              # present in github_projects (GitHub refresh has data for it)


class ProjectPaper(BaseModel):
    paper: PaperSummary
    role: ProjectRole
    note: str = ""
    added_at: str
    cite_key: str | None = None


class Project(ProjectSummary):
    repos: list[ProjectRepo] = []
    papers: list[ProjectPaper] = []    # cite first, then related; newest first within a role
    documents: list[DocumentSummary] = []   # notes and synced documents of the project, newest first


class ProjectCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = ""
    repos: list[str] = []              # "owner/repo" or github.com URLs
    status: ProjectStatus = "active"


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = None
    status: ProjectStatus | None = None
    use_in_brief: bool | None = None


class ProjectRepoAdd(BaseModel):
    repo: str = Field(min_length=3, max_length=300)


class ProjectPapersAdd(BaseModel):
    paper_ids: list[str] = Field(min_length=1, max_length=500)
    role: ProjectRole = "cite"


class ProjectPaperPatch(BaseModel):
    role: ProjectRole | None = None
    note: str | None = None


class ProjectImportRequest(BaseModel):
    text: str                          # ids / URLs / titles / BibTeX
    role: ProjectRole = "cite"
    status: PaperStatus = "done"       # reading status for papers new to the library
    push_to_alphaxiv: bool = False


class PaperBibtex(BaseModel):
    paper_id: str
    cite_key: str
    bibtex: str
    source: str                        # dblp|arxiv|generated|imported|zotero|user
    venue: str | None = None
    doi: str | None = None


class PaperBibtexUpdate(BaseModel):
    bibtex: str | None = None          # full entry; its key is rewritten to cite_key
    cite_key: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_:.\-]{1,100}$")


class ZoteroStatus(BaseModel):
    connected: bool
    username: str | None = None
    user_id: int | None = None
    can_write: bool = False
    default_status: PaperStatus = "to_read"
    last_sync_at: str | None = None
    last_sync_status: JobStatus | None = None
    last_error: str | None = None
    item_count: int = 0                # mirrored top-level items
    collection_count: int = 0
    pending_push: int = 0
    failed_push: int = 0


class ZoteroConnectRequest(BaseModel):
    api_key: str = Field(min_length=10, max_length=100)
    default_status: Literal["to_read", "done"] = "to_read"


class ZoteroCollection(BaseModel):
    key: str
    name: str
    parent_key: str | None = None
    item_count: int = 0
    project_id: int | None = None      # project linked to this collection


class ProjectZoteroLink(BaseModel):
    collection_key: str | None = None  # link an existing collection ...
    create: bool = False               # ... or create one named after the project (needs write access)


# ------------------------------------------------------------------------------------------------
# Documents, sources, full text, passages (docs/SOURCES.md)
# ------------------------------------------------------------------------------------------------
DocumentKind = Literal["note", "gdoc", "latex", "file", "zotero_note"]
DocumentFormat = Literal["markdown", "text", "latex", "bibtex"]
DocSourceKind = Literal["gdrive", "git"]


class ProjectRef(BaseModel):
    id: int
    name: str


class DocumentRef(BaseModel):
    id: int
    kind: DocumentKind
    title: str
    relation: Literal["about", "cites"] | None = None   # set when listed under a paper


class DocSourceRef(BaseModel):
    id: int
    kind: DocSourceKind
    name: str


class DocumentSummary(BaseModel):
    id: int
    kind: DocumentKind
    title: str
    format: DocumentFormat = "markdown"
    url: str | None = None             # the original (Google Doc, GitHub file, Zotero note)
    project: ProjectRef | None = None
    source: DocSourceRef | None = None
    origin: str = "ui"                 # who wrote it: ui|mcp, or where it came from: gdrive|git|zotero
    excerpt: str = ""                  # first ~300 characters of the body
    chars: int = 0
    paper_count: int = 0
    editable: bool = False             # notes are editable; synced documents are read-only here
    created_at: str
    updated_at: str
    modified_at: str | None = None     # the source's own modification time


class DocumentPaper(BaseModel):
    paper: PaperSummary
    relation: Literal["about", "cites"]


class Document(DocumentSummary):
    body: str = ""
    papers: list[DocumentPaper] = []


class DocumentCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    body: str = Field(default="", max_length=2_000_000)
    project_id: int | None = None
    paper_ids: list[str] = Field(default=[], max_length=200)   # papers the note is about


class DocumentPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    body: str | None = Field(default=None, max_length=2_000_000)
    project_id: int | None = None      # send null explicitly to detach from the project
    paper_ids: list[str] | None = Field(default=None, max_length=200)


class DocumentList(BaseModel):
    items: list[DocumentSummary]
    total: int


class DocSource(BaseModel):
    id: int
    kind: DocSourceKind
    ref: str                           # Drive folder/file id, or git URL
    name: str
    url: str | None = None             # web page of the folder / file / repository
    project: ProjectRef | None = None
    options: dict[str, Any] = {}       # gdrive {is_folder}; git {branch, include}
    enabled: bool = True
    has_token: bool = False            # a git token is stored (never returned)
    document_count: int = 0
    last_sync_at: str | None = None
    last_status: JobStatus | None = None
    last_error: str | None = None
    created_at: str


class DocSourceCreate(BaseModel):
    kind: DocSourceKind
    ref: str = Field(min_length=3, max_length=500)   # Drive link or id; git URL (github.com, Overleaf, ...)
    name: str | None = Field(default=None, max_length=200)
    project_id: int | None = None
    token: str | None = Field(default=None, max_length=500)   # git only (Overleaf git token)
    branch: str | None = Field(default=None, max_length=200)
    include: list[str] | None = None   # git: globs of files to pull (default *.tex, *.bib, *.md, *.txt)


class DocSourcePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    project_id: int | None = None      # send null explicitly to detach
    enabled: bool | None = None
    token: str | None = Field(default=None, max_length=500)   # "" removes the stored token
    branch: str | None = None
    include: list[str] | None = None


class Passage(BaseModel):
    """A chunk of a paper's full text or of a document that matched a passage search."""

    chunk_id: int
    paper: PaperSummary | None = None
    document: DocumentSummary | None = None
    page: int | None = None            # 1-based PDF page (papers)
    text: str                          # the whole chunk
    snippet: str | None = None         # keyword matches marked <mark>…</mark> (HTML-escaped otherwise)
    score: float | None = None


class PassageList(BaseModel):
    items: list[Passage]
    total: int


class SearchAll(BaseModel):
    papers: list[SearchHit] = []
    passages: list[Passage] = []
    documents: list[DocumentSummary] = []


class PageText(BaseModel):
    page: int
    text: str


class PaperTextPages(BaseModel):
    paper_id: str
    total_pages: int
    pages: list[PageText]


class FullTextStatus(BaseModel):
    eligible: int = 0                  # library papers (not inbox) that could have a full text
    ready: int = 0
    failed: int = 0
    unavailable: int = 0
    pending: int = 0                   # eligible papers not tried yet
    sample_due: int = 0                # sample-library papers due, fetched only by a run started by hand
    chunks: int = 0
    embedded: int = 0                  # chunks with a semantic vector


PaperDetail.model_rebuild()
Project.model_rebuild()
