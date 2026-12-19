# Research Assist — architecture

A single-user, self-hosted paper library + daily reading brief. One process serves the API, the web app,
the background jobs and scheduler and the MCP server on one port (8484). Ways to run it:

* `docker compose up` (Dockerfile, compose.yaml): everything in one image, published on 127.0.0.1 only,
  `RA_AUTH=none`, data in the `/data` volume, the embedding model baked in.
* `research-assist up` (launcher.py): builds `frontend/dist` when missing or stale, then serves on
  127.0.0.1:8484 and opens the browser.
* A Linux server with a systemd **user** service (`deploy/install.sh`), optionally published to the tailnet
  with `tailscale serve --https=8484` (tailnet only, never Funnel): Tailscale then supplies the identity
  that the auth layer checks.

`RA_AUTH` (see "Auth") decides who may use it. An empty database gets a sample library on its first start
(demo.py; `RA_DEMO=0` turns it off).

```
 browser (phone/laptop on tailnet)
        │ https://<host>.<tailnet>.ts.net:8484
 tailscale serve  ──adds Tailscale-User-Login headers──▶  uvicorn 127.0.0.1:8484
                                                            │
             FastAPI (backend/research_assist) ─────────────┤── SQLite (data/research-assist.db, FTS5)
                │         │             │                    └── fastembed bge-small (data/models)
                │         │             └─ arXiv API (metadata, public)
                │         └─ GitHub REST API (token from `gh auth token` / PAT / OAuth device flow)
                └─ agent harness: `claude -p` (claude_cli.py) ── claude.ai alphaXiv connector (MCP)
```

## How it works

The diagram above shows how requests reach the server; this one shows the whole app at a glance:

```
browser ─▶ uvicorn :8484 ── FastAPI (backend/) ── SQLite + FTS5 + bge-small embeddings (data/)
                              ├─ agent harness (`claude -p`) ── claude.ai connectors (alphaXiv, Google Drive)
                              ├─ arXiv API, DBLP (metadata, BibTeX)   ├─ GitHub API   └─ Zotero Web API
                              ├─ background jobs + scheduler          └─ MCP server (/mcp)
React web app (frontend/), served by the same process
```

alphaXiv is reached through the agent harness signed in on the server: the app asks a small model to make
exact alphaXiv tool calls and reads the raw tool results from the stream (no extra OAuth, no data retyped by
a model). Details: the sections below, API: [API.md](API.md),
projects and Zotero: [PROJECTS.md](PROJECTS.md), sources: [SOURCES.md](SOURCES.md),
agents: [MCP.md](MCP.md), theme: [THEME.md](THEME.md).

## Why `claude -p` for alphaXiv
The AI features are agent runs in the agent harness (Claude Code's CLI), driven by `claude_cli.py`. The
alphaXiv MCP server (`https://api.alphaxiv.org/mcp/v1`) is connected to the claude.ai account the harness
is signed in to, and a headless `claude -p` on this host inherits that connector, so the app reaches
alphaXiv with no extra OAuth. Two usage patterns:

1. **Bridge (deterministic data):** a cheap model (`bridge_model`, default haiku) is told to call specific
   alphaXiv tools with exact arguments; the app reads the **raw tool results** from the stream
   (`ClaudeRun.tool_calls[*].result_text`) and verifies the model passed the requested arguments. Data
   never passes through model-written text. ~5–10 s and <$0.01 per session; batch several tool calls
   into one session whenever possible. Results over ~70 KB (a library listing, a new paper's full text)
   reach the model only as a 2 KB `<persisted-output>` preview; `parse_stream` reads the raw output from
   the stream event's `tool_use_result`, and a preview is never used as data.
2. **Agent (judgement):** the daily brief and "Ask this paper" give a stronger model (`brief_model` /
   `qa_model`) a tool allowlist and a JSON schema, and use `ClaudeRun.structured`.

See `claude_cli.py` docstring for the verified CLI behaviour (flags that must NOT be used, etc.).
Nothing starts the harness while `claude_cli.connection_state()` says it is missing or signed out:
alphaXiv calls and "Ask this paper" fail at once with what to do (`alphaxiv.require_claude`), and so does
starting a job that only runs through the harness by hand (`POST /api/jobs/{kind}`,
`routes/system.NEEDS_CLAUDE`, 503 from `claude_cli.unavailable_reason`), so no job is left to fail. Pushes
stay queued until the scheduler sees a signed-in harness. The web app shows "Set up the agent harness" in
place of those actions (Discover, AI overview, Ask this paper, Settings → alphaXiv Sync now, Interests'
Suggest updates and Seed from library, adding a Google Drive source).
At most 2 harness processes run at once; `run_claude(slot_wait_s=…)` bounds the wait for a free slot
(it counts against `timeout_s`; default half of it) and raises `ClaudeBusy` after it. Request handlers
wait 20 s (`alphaxiv.INTERACTIVE_SLOT_WAIT_S`), background jobs longer.

## alphaXiv tool reference (as observed)
Full names are `mcp__claude_ai_Alphaxiv__<short>`; build them with `claude_cli.alphaxiv_tool(short)`.

| short name | args | raw result |
|---|---|---|
| `list_library` | `{include_papers: bool, paper_ids_or_urls?: [..≤50]}` | JSON `{folders:[{folder_id,name,type,parent_id,sharing_status,paper_count,papers?:[{universal_paper_id,title,type:"public"\|"private",publication_date}],papers_truncated?}]}` — see `tests/fixtures/list_library.json`. With `paper_ids_or_urls` also `paper_membership:[{universal_paper_id,in_folders:[{folder_id,name,type}]}]` (`[]` = in no folder) — see `tests/fixtures/list_library_membership.json` |
| `discover_papers` | `{keywords:[..], question, difficulty:1-10, prioritize?:"default"\|"recency"\|"historical"\|"popular", published_after?, published_before?}` | Markdown list, one paper per line: `N. [ID=2612.08461] **Title** (https://www.alphaxiv.org/abs/<id>?utm…). Published YYYY-MM-DD by Org1, Org2 · V votes · W views: abstract excerpt...` — see `tests/fixtures/discover_papers.txt` (~40 results) |
| `get_for_you_feed` / `get_hot_feed` | `{limit: 1-200}` | JSON `{papers:[{universal_paper_id}]}` (ids only; may include non-paper link blogs; may return more than limit) |
| `get_paper_content` | `{url: "https://arxiv.org/abs/<id>", fullText?: bool}` | Markdown "Research Report" (~20 KB) — see `tests/fixtures/get_paper_content.md` |
| `answer_pdf_queries` | `{paper: id\|url\|title, queries: [..]}` | XML `<paper id><page num>…` raw page text (NOT an answer — a model must read it) |
| `save_papers_to_folder` | `{paper_ids_or_urls:[..≤50], folder_id?}` (default folder = Want to read) | confirmation text |
| `remove_papers_from_folder`, `move_papers_between_folders` | load the schema with ToolSearch when implementing | confirmation text |
| `list_followed_researchers`, `get_researcher_papers` | see tool schemas | text |

Default folders by `type`: `default-to-read` ("Want to read"), `default-reading`, `default-completed`,
`default-publications`, `private-papers`. A paper may be in several folders.

**Never call write tools (save/remove/move/create_folder/delete_folder/follow…) against the real account
from tests or while developing.** Unit tests use fixtures and `fake_claude`. Live checks of write paths
are done by the integrator in a throwaway folder.

## Status model and two-way sync
Local `papers.status`: `inbox` (suggested by a brief/discovery, not yet accepted) → `to_read` → `reading`
→ `done`; `archived` = shelved. Mapping to alphaXiv default folders:

| alphaXiv membership | implied status |
|---|---|
| in `default-completed` | `done` |
| else in `default-reading` | `reading` |
| else in any folder (`default-to-read` or a custom folder) | `to_read` |

Pull (sync job): for each library paper compute the implied status. If it differs from the stored
`remote_status`, alphaXiv changed since we last looked → apply it locally (origin `alphaxiv_sync`) unless a
*pending* outbox op exists for that paper (local change not yet pushed wins). Always store the new
`remote_status`. Papers that vanished from alphaXiv get `in_alphaxiv = 0` (never deleted locally).
Statuses learnt from a source rather than changed now leave `started_at`/`finished_at` NULL: papers the
pull (or a Zotero sync, or an import) creates, inbox papers a Zotero sync or an import promotes, and every
status change applied by the first alphaXiv sync (no folders mirrored yet). After that, a change seen
between two pulls is stamped like a local change, including a local paper (e.g. an inbox brief pick) that
newly appears in Reading or Completed. The brief only counts papers with a `finished_at` as recently done.

Push (outbox job, only when `alphaxiv_two_way_sync`): local status changes enqueue `set_status`
(`papers.enqueue_alphaxiv`). The processor makes the default-folder membership match: `to_read` → in
Want to read; `reading` → in Reading, removed from Want to read; `done` → in Completed, removed from Want
to read & Reading; `archived` → removed from Want to read & Reading (custom folders untouched); `inbox` →
nothing. Papers without an arXiv id or alphaXiv id are skipped (op marked done with a note). Each batch
takes two agent runs: (1) the saves, plus `list_library` with `paper_ids_or_urls` for the papers that
must leave folders (the local mirror can be hours old: a paper marked Completed on the phone since the
last pull must still leave Completed); (2) the removals, only from folders alphaXiv reported, and only for
papers whose saves all succeeded (a failed save never leaves a paper in no folder; its op is retried).
That answer replaces the papers' mirror rows; after a successful push `remote_status` is derived from the
resulting membership, so the next pull sees no remote change. A failed session counts an attempt on each op
of the batch (after 5 an op is `failed`), except `AlphaxivBusy` (every harness slot taken): nothing was
tried, so the ops stay pending uncounted for the next run.

## Module ownership and interfaces
Skeleton (integrator-owned — do not rewrite; small fixes allowed if genuinely broken, mention them):
`config.py`, `db.py`, `models.py`, `claude_cli.py`, `jobs.py`, `scheduler.py`, `app.py`, `maintenance.py`,
`__main__.py`, `routes/system.py`, `migrations/001_init.sql`, `tests/conftest.py`, `tests/test_skeleton.py`.
Schema changes: add `migrations/00N_<owner>.sql` (N = 2 core, 3 alphaxiv, 4 signals, 5 brief).

### core — `auth.py`, `papers.py`, `search.py`, `embeddings.py`, `arxiv.py`, `importer.py`, `library_jobs.py`, `routes/papers.py`
```python
# arxiv.py
normalize_arxiv_id(text: str) -> str | None   # "2501.12948v2", "arXiv:2501.12948", arxiv.org/abs|pdf/..., alphaxiv.org/abs|overview/..., "hep-th/9901001" → bare id without version
@dataclass ArxivMeta(arxiv_id, title, authors: list[str], abstract, published_date, updated_date, categories: list[str], abs_url, pdf_url)
fetch_metadata(ids: list[str]) -> dict[str, ArxivMeta]   # batched ≤100/request, ≥3 s between requests (arXiv policy), retries; missing ids omitted
search_title(title: str) -> ArxivMeta | None             # ti:"..." query; accept only a close title match

# papers.py  (all JSON list columns are python lists in/out; ids are canonical paper ids)
paper_id_for(arxiv_id: str | None = None, alphaxiv_id: str | None = None, url: str | None = None) -> str
get_paper(paper_id) -> dict | None              # row as dict with JSON decoded
get_summaries(ids: list[str]) -> dict[str, PaperSummary]   # includes folders
get_detail(paper_id) -> PaperDetail | None
upsert_paper(fields: dict, *, origin: str, status: str | None = None) -> tuple[str, bool]
    # insert or merge: fills missing metadata, never blanks existing fields, never changes status of an
    # existing row unless `status` is given AND the row is 'inbox' (promotion). Returns (id, created).
set_status(paper_id, status, *, origin: str = "ui", reading_dates: bool = True) -> None
    # timestamps (status_changed_at, started_at, finished_at; reading_dates=False keeps the last two), event row; if origin != 'alphaxiv_sync'
    # and settings.alphaxiv_two_way_sync and the paper has an arxiv_id/alphaxiv_id → enqueue_alphaxiv(paper_id, "set_status", {"status": status})
update_paper(paper_id, patch: PaperPatch, *, origin: str = "ui") -> PaperDetail
record_event(paper_id, kind, from_value, to_value, origin) -> None
enqueue_alphaxiv(paper_id, op, args) -> None    # supersedes older pending ops with same (paper_id, op); submits job 'alphaxiv_outbox' if registered and the harness can run
library_ids(statuses=("to_read","reading","done","archived")) -> set[str]

# embeddings.py  (fastembed "BAAI/bge-small-en-v1.5", cache in config.models_dir; degrade gracefully if unavailable)
available() -> bool;  model_name() -> str
embed_texts(texts: list[str]) -> numpy.ndarray   # (n, d) float32, L2-normalised
paper_text(row) -> str                           # title + abstract (what gets embedded)
ensure_paper_embeddings(paper_ids: list[str] | None = None) -> int   # (re)embed missing/stale; returns count
vectors(paper_ids: list[str] | None = None) -> tuple[list[str], numpy.ndarray]

# search.py
search_papers(q: str | None, *, status: list[str] | None, folder: str | None, tag: str | None, source: str | None,
              mode: SearchMode = "hybrid", sort: str = "relevance", limit=50, offset=0) -> PaperList
rank_by_profile(profile: list[tuple[str, float]], *, statuses=("to_read",), limit=40, exclude: set[str] = set())
    -> list[tuple[str, float]]   # weighted semantic similarity of papers to (text, weight) pairs (interests, projects);
                                 # falls back to keyword overlap if embeddings unavailable

# importer.py
parse_references(text: str) -> list[ParsedRef]   # lines or BibTeX → {line, arxiv_id?|url?|title?}
import_references(req: ImportRequest) -> ImportResult

# auth.py
class AuthMiddleware            # see "Auth" below; sets request.state.identity = models.Me
owner_login() -> str | None     # this node's owner from `tailscale status --json` (cached; RA_AUTH=tailscale)
access_token() -> str           # RA_TOKEN, else one generated into the secrets file (RA_AUTH=token)

# library_jobs.py — jobs: 'enrich' (arXiv metadata for papers lacking abstract/authors; chains 'embed'),
#                         'embed' (ensure_paper_embeddings)
```

### alphaxiv — `alphaxiv.py`, `sync.py`, `routes/alphaxiv.py`
```python
# alphaxiv.py
class AlphaxivError(RuntimeError)
call_tools(calls: list[tuple[str, dict]], *, model: str | None = None, timeout_s: float = 300) -> list[ToolCall]
    # ONE agent run that makes all calls (in parallel where possible); returns results aligned with
    # `calls`; verifies each tool was called with exactly the requested args (retry once otherwise);
    # raises AlphaxivError if the connector is unavailable or a call is missing/errored.
call_tool(short_name, args, **kw) -> str
list_library() -> dict                                   # parsed JSON (include_papers=True)
parse_discover(text: str) -> list[dict]                  # → DiscoverResult fields
discover(question, keywords, prioritize="default", difficulty=4) -> list[DiscoverResult]
feed_ids(kind: Literal["hot","for_you"], limit=30) -> list[str]
feed_cached(kind, limit=30) -> (list[DiscoverResult], cached)  # one 200-id fetch per kind, cached 1 h
get_overview(paper_id, refresh=False) -> Overview        # cached in papers.overview; one fetch per paper at a time
ask_paper(paper_id, question) -> PaperQA                 # agentic (qa_model, answer_pdf_queries + get_paper_content)
# sync.py — jobs 'alphaxiv_sync' (pull; chains 'enrich' when new papers appeared, and 'interests_seed' if no
#            interests exist), 'alphaxiv_outbox' (push; loops until no pending ops remain)
derive_status(folder_types: set[str]) -> str
```

### signals — `github.py`, `interests.py`, `routes/signals.py`
```python
# github.py
is_connected() -> bool; connected_login() -> str | None; get_status() -> GithubStatus
get_token() -> str | None                     # per mode: `gh auth token` (cached 10 min) | secret 'github_token'
active_projects(included_only=True) -> list[dict]   # for the brief: full_name, summary, keywords, description, last_activity_at
focus_summary() -> str | None                 # paragraph: what the user is working on now
# job 'github_refresh' — fetch activity, summarise with an agent run (no tools), store; private repos only if settings allow
# interests.py
list_interests(active_only: bool = False) -> list[Interest]
ensure_seeded() -> int                         # seed from library folders/titles (+ GitHub focus) when the table is empty
# jobs 'interests_seed', 'interests_suggest' (suggestions stored with source='suggested', active=0)
```

### brief — `brief.py`, `routes/briefs.py`
```python
# job 'brief' args {date?: 'YYYY-MM-DD', force?: bool}
get_brief(date: str) -> Brief | None; list_briefs(limit=30) -> list[BriefSummary]
set_feedback(item_id: int, feedback: Feedback | None) -> BriefItem
build_context(date) -> dict        # deterministic gathering (exposed for tests)
render_markdown(brief: Brief) -> str; render_atom(briefs: list[Brief], base_url: str) -> str
```
* Context budget (60 KB): `library_ids` holds only arXiv ids recent enough to be "new" (DOI/Zotero keys
  never are); over budget, that hint, history and long texts are cut before the backlog.
* The agent reads the focus with `get_paper_content` and new papers with `answer_pdf_queries` (focused
  queries): a new paper's full text comes back as a 2 KB preview the agent cannot open.
* Regenerating (`force`) keeps items with feedback as history (`brief_items.replaced_at`, migration
  `010_brief_replaced_at.sql`): hidden from the brief, still read by `_recent_feedback`,
  `interests.suggestion_signals` and the paper's brief mentions. Suggestions the user touched survive.
* A run with no successful alphaXiv search saves an `ai` brief with `error` set (shown on Today),
  unless new papers are turned off (`brief_new_count` 0), in which case the prompt skips the search.

### sources — `passages.py`, `documents.py`, `annotations.py`, `fulltext.py`, `sources.py`, `drive.py` (docs/SOURCES.md)
Everything about the user's research beyond paper metadata, migration `011_sources.sql`:
* `passages.py` — the `chunks` store (≈1,400-character passages that never span PDF pages) and passage
  search (FTS5 + semantic, RRF like search.py); job `passages_embed` computes their vectors.
* Heat: minutes of all-core embedding can drive a small machine into its thermal limit (throttling, or a
  hard reset). The model runs on one ONNX thread (`RA_EMBED_THREADS`), bulk embedding waits whenever the
  CPU is ≥ 75 °C until it is < 62 °C (`embeddings.wait_until_cool`, k10temp/coretemp via hwmon; fails the
  job after 10 min hot), and `passages_embed` rests as long as each 16-passage batch took.
* `fulltext.py` — job `fulltext`: arXiv PDF (else the Zotero-stored PDF) → `pdftotext` → page texts →
  chunks. Daily at 03:30, chained by alphaxiv_sync / zotero_sync / new papers; ≤200 papers per run, then a
  chained follow-up; shares arxiv.py's request throttle.
* `annotations.py` — `paper_annotations` (Zotero child notes and PDF annotations from zotero_sync's child
  pass; alphaXiv highlights from job `alphaxiv_notes_sync`, chained by alphaxiv_sync). Their text is kept in
  `papers.annotations`, a `papers_fts` column, so library search finds papers by what you highlighted.
* `documents.py` — notes (editable, written in the app or by an MCP agent) and mirrored documents
  (read-only: standalone Zotero notes, Google Drive files, git files), linked to papers (`about` / `cites`).
* `sources.py` + `drive.py` — job `sources_sync` (every sync_interval_hours while a source is enabled):
  Google Drive through the agent harness's Drive connector (only the folders/files the user added), git
  repositories (Overleaf, GitHub) by shallow clone with an optional token from the secrets file.

### sample library — `demo.py` (+ `demo_data/`)
`seed()` loads real arXiv papers (`demo_data/arxiv.json`: metadata and arXiv BibTeX fetched once, stored
verbatim, so no enrichment or BibTeX job runs) with made-up reading history, notes, highlights, interests,
projects, GitHub repos and briefs (`demo_data/sample.json`), dated relative to today; it writes no jobs.
`autoseed()` runs it from the lifespan when the database is empty and `RA_DEMO` isn't 0. The `demo` state key
records what was loaded. Sample papers never reach alphaXiv (`papers._enqueue_row` skips them), the
alphaXiv notes sync keeps their highlights, the nightly full-text sweep skips them, and `release()` (called
by the alphaXiv sync) makes a paper the user's own alphaXiv library holds an ordinary one. `clear()`
removes it all but keeps papers alphaXiv, Zotero or the user's projects also have (minus the made-up
notes, tags and ratings); a cleared library is never loaded again automatically, only by hand (`seed()`
from `research-assist demo seed`, which also embeds it, or `POST /api/demo/seed`, offered by an empty
Today page). The state records the zone it was dated in: `follow_timezone()` (lifespan, and `PUT
/api/settings` with a timezone) re-dates it when the zone changes, e.g. when the web app adopts the
browser's zone after the container loaded the sample in UTC. Each timestamp keeps its local time of day and
its distance in days from the day of loading; rows written after loading are left alone.

### launcher — `launcher.py`
`research-assist up`: builds the web app when `frontend/dist/index.html` is missing or older than any
frontend source (`npm ci` only when `node_modules` is older than the lockfile; a Node.js older than the
build tools need, 20.19 / 22.12, is named instead of failing mid-build), checks the port, prints the
web and MCP addresses and which optional tools (the agent harness, pdftotext, git) it found, opens the
browser once `/api/health` answers, and runs uvicorn like `serve`. In the Docker image `serve` prints the
host address to open instead (`announce_in_container`: the published port from `RA_PUBLISHED_PORT`, the
MCP address and how to sign the harness in), once `/api/health` answers.

### mcp — `mcp_server.py` (docs/MCP.md)
Tools for coding agents over Streamable HTTP at `/mcp`, mounted by `app.py` (`build_server()` +
`http_routes()`; the lifespan runs `session_manager.run()`). Stateless, JSON responses, behind the same
`auth.py` middleware (the SDK's own localhost-only DNS-rebinding check is off: the Host allowlist covers it).
Tools only call the modules above; writes pass `origin="mcp"`.

### frontend — `frontend/` (Vite + React 19 + TypeScript + TanStack Query)
Talks only to the HTTP API in `docs/API.md`; mirrors `models.py` in `frontend/src/api/types.ts`.
* Paper notes and project descriptions autosave through `hooks/useAutosave.ts`: saves are serialized,
  newer server text is adopted while there are no local edits, and a clash with unsaved local text is
  shown (keep mine / load theirs) instead of overwritten (PATCH is last-writer-wins). Unsaved text is
  also kept in localStorage (`ra-draft:*`) until the server has it, and is flushed on unmount and on
  page hide (keepalive only under 60 KB, the browsers' keepalive body limit).
* A failed background refetch keeps the loaded page on screen with a notice. Optimistic paper
  mutations roll back only the fields they changed. A question still `running` after 10 min stops
  polling and is shown as stalled.

## Auth
`RA_AUTH` picks who may use the server (config.py, auth.py `AuthMiddleware`); `GET /api/me` (`auth`) and
`GET /api/status` (`auth_mode`) report it, and Settings → Access explains it.

| mode | allowed | identity |
|---|---|---|
| `local` (default) | direct loopback connections only: no `X-Forwarded-For` / `Forwarded` / `Tailscale-*` header (curl on the server, the browser on the same machine). Else 403 | `Me(via="local")` |
| `token` | a valid access token, from loopback too: `Authorization: Bearer` (agents, MCP), the `ra_token` cookie (HttpOnly, SameSite=Strict, Secure on https) or `?token=` (an API call, or a sign-in link: the cookie is set and a 303 strips the token from the URL). Page loads without it get a sign-in form (`/auth/login`, `/auth/logout`); API calls get 401 with `WWW-Authenticate: Bearer` | `Me(via="token")` |
| `tailscale` | behind `tailscale serve`, which adds `Tailscale-User-Login` / `-Name` / `-Profile-Pic` to requests from user-owned devices (none for tagged ones): allowed iff the login is this node's owner (`owner_login()`) or in `settings.allowed_logins`; direct loopback requests as in `local`. Else 403 | `Me(via="tailscale", login, …)` or `Me(via="local")` |
| `none` | anyone who can connect. Refused at startup (`Config.check_bind`) unless the bind is loopback or `RA_IN_CONTAINER=1` (the Docker image, whose port compose publishes on 127.0.0.1) | `Me(via="none")` |

The token is `RA_TOKEN`, else one generated into the secrets file on first use; `research-assist token`
prints it with a sign-in link and the MCP header, `token --rotate` replaces a generated one. `serve` never
prints it, and the access log shows `?token=[redacted]` (`auth.redact_access_log`), since both usually end
up in a journal.

In every mode, in this order:
* `/api/health` is always allowed.
* **Host check** (DNS rebinding): the `Host` header's name (any port, case and trailing dot ignored) must be
  `127.0.0.1`, `localhost`, `[::1]`, the `RA_PUBLIC_URL` host, or (tailscale mode only) this node's tailnet
  name (`Self.DNSName` from `tailscale status --json`, cached; asked only for other names). Else **421**.
  It runs before the identity rules: a page whose own name was rebound to 127.0.0.1 is same-origin to the
  browser and arrives from loopback, so it could otherwise pass as "local" or forge
  `Tailscale-User-Login`. `tailscale serve` keeps the browser's Host. Also applies under
  `RA_DEV_NO_AUTH=1`, since a dev server admits every loopback client and may share the real data dir.
  TestClient's default Host `testserver` is accepted only while pytest is running a test. To reach the
  server by a LAN address or name, set `RA_PUBLIC_URL` to it.
* **Cross-site browser requests** → 403 (also under `RA_DEV_NO_AUTH`). Requests without `Origin` /
  `Sec-Fetch-*` headers (curl, scripts, feed readers, old clients) are unaffected.
  * Writes (any method but GET/HEAD/OPTIONS), the sign-in form included: refused when `Origin` is present
    and isn't this Host (`null` included), or `Sec-Fetch-Site` is `cross-site`/`same-site` (CSRF: forms,
    `fetch` from other sites).
  * `/api/*` reads: refused when `Sec-Fetch-Dest` is `image`/`script`/`style`/`iframe`/`frame`/`object`/
    `embed`/`audio`/`video`/`track`/`font`, or `Sec-Fetch-Site` is `cross-site`/`same-site` unless it is
    a clicked top-level link (`Sec-Fetch-Mode: navigate`, `Sec-Fetch-Dest: document`, `Sec-Fetch-User: ?1`).
    Pages outside `/api` (the SPA, `/feed/briefs.atom`) can be opened from anywhere.
* `RA_DEV_NO_AUTH=1` → allow, identity `Me(via="dev")`.
* Then the mode's rule above.

Every HTTP response (SPA included) carries `X-Frame-Options: DENY` and
`Content-Security-Policy: frame-ancestors 'none'`, so no other site can frame the app (clickjacking).

## Develop

```bash
uv run --project backend pytest backend/tests          # backend tests (no network); -m live for live checks
uv run --project backend research-assist serve --port 8495
cd frontend && npm ci && RA_BACKEND_URL=http://127.0.0.1:8495 npm run dev    # web app with hot reload
uv run --project backend research-assist job alphaxiv_sync   # run any job by hand (`jobs` lists them)
```

In PowerShell, set the variable first: `$env:RA_BACKEND_URL="http://127.0.0.1:8495"; npm run dev`.

CI (`.github/workflows/ci.yml`) runs the backend tests, the web app build and the Docker build.

## Conventions
* Python 3.13, type hints, `from __future__ import annotations`. Synchronous FastAPI endpoints (`def`) —
  they run in the threadpool and use `db.conn()`.
* Long work (anything calling the harness for more than one quick bridge call, network fan-out) runs as a
  job; endpoints return `Job` (202) and the UI polls `/api/jobs/{id}`. `jobs.submit` reuses a *queued*
  job of the same kind and args; a submit while one runs queues one follow-up run (it may have chosen its
  worklist before the change), and repeats coalesce into it. One job per kind runs at a time; the others
  wait in a per-kind queue without holding one of the 4 workers. Every job holds `data/jobs.lock` shared;
  `python -m research_assist job <kind>` holds it exclusively, so a job run by hand never overlaps the
  server's jobs (it waits for running ones; new ones wait for it). The lock uses `flock`, so on Windows
  there is none: don't run jobs by hand there while the server is busy.
* Timestamps: `db.now_iso()`; "today": `db.today_local()`.
* Errors: raise `HTTPException` with a helpful `detail`; never leak tokens.
* Tests live in `backend/tests/test_<module>.py`, run with `cd backend && uv run pytest`. No network in
  unit tests (use fixtures, `fake_claude`, `respx` for httpx). Live checks: `@pytest.mark.live`.
