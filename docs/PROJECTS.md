# Research projects & citations (spec)

User request: *"keep citations for specific research projects. I should be able to create projects,
associate GitHub links with them, and keep a running BibTeX library."*

A **project** is a research effort (a paper in progress, an experiment line, a course project). It has a
description, linked GitHub repositories, and a set of papers — each either `cite` (in, or going into, the
bibliography) or `related` (relevant reading). Every project exports a `.bib` file at a stable URL.
Projects are also the strongest signal for the daily brief.

Terminology in the UI: **Projects** = these user-defined research projects. The auto-detected GitHub
activity (`github_projects` table, Settings → GitHub) is called **Repositories** in the UI.

## Data (migrations/006_projects.sql)
```sql
CREATE TABLE projects (
  id           INTEGER PRIMARY KEY,
  name         TEXT NOT NULL,
  slug         TEXT NOT NULL UNIQUE,          -- from name; used for the .bib filename
  description  TEXT NOT NULL DEFAULT '',      -- markdown: goal, research questions, current angle
  status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','archived')),
  use_in_brief INTEGER NOT NULL DEFAULT 1,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
CREATE TABLE project_repos (
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  full_name  TEXT NOT NULL COLLATE NOCASE,    -- "owner/repo"
  added_at   TEXT NOT NULL,
  PRIMARY KEY (project_id, full_name)
);
CREATE TABLE project_papers (
  project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
  paper_id   TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
  role       TEXT NOT NULL DEFAULT 'cite' CHECK (role IN ('cite','related')),
  note       TEXT NOT NULL DEFAULT '',        -- why it matters to this project
  added_at   TEXT NOT NULL,
  PRIMARY KEY (project_id, paper_id)
);
CREATE INDEX project_papers_paper_idx ON project_papers(paper_id);
ALTER TABLE papers ADD COLUMN cite_key TEXT;        -- stable once assigned (a Zotero key may replace a generated one); unique
ALTER TABLE papers ADD COLUMN cite_key_source TEXT; -- auto|imported|zotero|user (migration 009)
ALTER TABLE papers ADD COLUMN bibtex TEXT;          -- entry used for export (key = cite_key)
ALTER TABLE papers ADD COLUMN bibtex_source TEXT;   -- dblp|arxiv|generated|imported|user
ALTER TABLE papers ADD COLUMN venue TEXT;           -- e.g. "NeurIPS 2025" when known
ALTER TABLE papers ADD COLUMN doi TEXT;
CREATE UNIQUE INDEX papers_cite_key_idx ON papers(cite_key) WHERE cite_key IS NOT NULL;
```
Non-arXiv references (books, venue-only papers) become papers with id `doi:<doi lowercased>` when a DOI
exists, else `bib:<cite_key>`; `source='import'`; their imported BibTeX is kept verbatim
(`bibtex_source='imported'`).

## BibTeX (bibtex.py)
* **Cite keys**: `<first-author-lastname><year><first-significant-title-word>`, ASCII-folded lowercase
  (`guo2025deepseek`); on collision append `b`, `c`, … Assigned on first need, then never changed except by
  the user (PUT validates uniqueness and BibTeX-key syntax).
* **Entry resolution** (job `bibtex_fill`, and on demand): prefer the published version — DBLP title
  search `https://dblp.org/search/publ/api?q=…&format=json&h=5`, accept a close title match (normalised
  ratio ≥ 0.9) whose venue isn't CoRR, fetch `https://dblp.org/rec/<key>.bib`, set `venue`/`doi`; else the
  arXiv `@misc` (`https://arxiv.org/bibtex/<id>` or generated from metadata: title, author list
  `Last, First and …`, year, eprint, archivePrefix, primaryClass, url). Always rewrite the entry key to
  `cite_key`. Be polite: ≥1 s between DBLP requests, 3 s for arXiv (reuse arxiv.py's throttle),
  timeouts, cached results. User-edited entries (`bibtex_source='user'`) are never overwritten.
* **Parsing** imported `.bib`: brace/quote-aware, handles `@string`, comments, nested braces, LaTeX
  accents left as-is. Each entry → arXiv id when `eprint`/`arxiv`/`url`/`doi 10.48550/arXiv.*` says so
  (then it's a normal arXiv paper and the imported entry is kept as its `bibtex` only if the paper has
  none), else a non-arXiv paper as above. The importer's existing BibTeX handling is replaced by this.
* **Export**: entries sorted by cite key; `@comment{Exported by Research Assist <date> — project <name>}`
  header; any missing entries are generated on the fly from metadata (and queued for `bibtex_fill`).

## API additions
| method & path | body / query | response |
|---|---|---|
| GET `/api/projects?status=` | | *ProjectSummary*[] (active first, then updated desc) |
| POST `/api/projects` | `{name, description?, repos?: string[], status?}` | *Project* (201) |
| GET `/api/projects/{id}` | | *Project* |
| PATCH `/api/projects/{id}` | `{name?, description?, status?, use_in_brief?}` | *Project* |
| DELETE `/api/projects/{id}` | | 204 (papers stay in the library) |
| POST `/api/projects/{id}/repos` | `{repo}` — `owner/name` or a github.com URL; validated against GitHub when connected | *Project* |
| DELETE `/api/projects/{id}/repos/{owner}/{repo}` | | *Project* |
| POST `/api/projects/{id}/papers` | `{paper_ids: string[], role?: 'cite'\|'related'}` | *Project* |
| PATCH `/api/projects/{id}/papers/{paper_id}` | `{role?, note?}` | *ProjectPaper* |
| DELETE `/api/projects/{id}/papers/{paper_id}` | | 204 |
| POST `/api/projects/{id}/import` | `{text, role?: 'cite', status?: 'done', push_to_alphaxiv?: false}` — ids/URLs/titles/BibTeX | *ImportResult* (+ all resolved papers attached to the project) |
| GET `/api/projects/{id}/bibtex?role=` | | `text/x-bibtex; charset=utf-8`, `Content-Disposition: attachment; filename="<slug>.bib"` |
| GET `/api/projects/{id}/suggestions?limit=10` | | *SearchHit*[] — library papers most similar to the project (description + repo summaries + its papers), not already in it |
| GET `/api/papers/{id}/bibtex` | | `{cite_key, bibtex, source, venue, doi}` (generates key/entry if missing) |
| PUT `/api/papers/{id}/bibtex` | `{bibtex?, cite_key?}` | same shape; 409 on duplicate key, 422 on unparsable entry |
| POST `/api/papers/{id}/bibtex/refresh` | | same shape (re-resolve via DBLP/arXiv unless user-edited) |
| GET `/api/papers?project={id}` | | filter by project membership |

Models: *ProjectSummary* `{id, name, slug, description, status, use_in_brief, paper_count, cite_count,
repo_count, created_at, updated_at}`; *Project* = summary + `repos: ProjectRepo[]` + `papers: ProjectPaper[]`;
*ProjectRepo* `{full_name, html_url, description, language, private, summary, last_activity_at, tracked}`
(joined from `github_projects` when known; `tracked` = present there); *ProjectPaper* `{paper:
PaperSummary, role, note, added_at, cite_key}`. *PaperDetail* gains `projects: [{id, name, role}]`,
`cite_key`, `venue`, `doi`.

## Integrations
* **GitHub**: `github_refresh` always fetches repos linked to active projects (even when not recently
  pushed; they're never dropped by the lookback window) and stores them in `github_projects`.
* **Brief**: each active project with `use_in_brief` contributes to `build_context` (name, description,
  repo summaries, titles of its last 20 papers) and to the ranking profile (weight 0.9). The agent may
  name projects in `connects_to`. Brief cards get an "Add to project" action.
* **Interests**: `interests_seed`/`interests_suggest` include project descriptions.
* **UI**: Projects list + project page (description editor, repos with activity, papers split by role with
  notes and cite keys, add papers via search/paste/BibTeX, suggestions, "Download .bib", copy
  `\cite{…}` keys). Paper drawer: Projects section (add/remove, role) and a BibTeX panel (view, copy,
  edit, refresh). Library: project filter + bulk "Add to project".

## Zotero sync (decided: Zotero stays the citation manager; the app syncs with it)
The user keeps Zotero (browser connector, Word/Docs plugins, Better BibTeX for LaTeX). Research Assist:
1. **imports the whole Zotero library** (searchable, feeds the brief), incrementally;
2. **links each project to a Zotero collection** (existing, or a new one it creates) and keeps them in step;
3. **adds new citations to that collection** when a paper is added to a project as `cite`.

**Connection.** The user pastes a Zotero API key (zotero.org/settings/keys; "Allow library access", plus
"Allow write access" for step 3). `GET https://api.zotero.org/keys/<key>` returns `userID`, `username`
and `access` — no user id needs typing. Key stored with `config.write_secret('zotero_api_key', …)`, never
returned by the API; user id / username / write access / default status in `db.set_kv('zotero', …)`.
Requests send `Zotero-API-Version: 3` and `Zotero-API-Key`, honour `Backoff` / `Retry-After` / 429.

**Pull (job `zotero_sync`, scheduled with the alphaXiv sync interval; triggerable).** Incremental via
library versions (`?since=<last version>`, `Last-Modified-Version` header), following Zotero's sync recipe:
list the keys changed since then (`/users/{uid}/collections?format=versions`,
`/users/{uid}/items/top?format=versions`), then fetch those objects by key, 50 per request
(`?collectionKey=…`, `/users/{uid}/items?itemKey=…&format=json&include=data,bibtex&includeTrashed=1`), so an
item deleted mid-sync cannot shift another out of an offset page; deletions come from
`/users/{uid}/deleted?since=` and `/users/{uid}/items/trash?format=versions`. The stored library version is
the oldest listing's, so anything changed during a pass is fetched again next time. Item → paper:
* arXiv when `archiveID` is `arXiv:<id>`, the URL is arxiv.org/abs|pdf, the DOI is `10.48550/arXiv.<id>`, or
  `extra` has `arXiv: <id>` → canonical arXiv id (merges with alphaXiv/library rows);
* else DOI → `doi:<doi>`; else `zotero:<itemKey>`.
* Fields: title, creators → "First Last", `date` → published_date (best effort), `abstractNote`, venue from
  `publicationTitle`/`proceedingsTitle`/`conferenceName`, DOI, url, tags (lowercased, unioned with local tags,
  never removed locally).
* **Citation keys**: if the item has a Better BibTeX / native key (`data.citationKey`, or an `extra` line
  `Citation Key: <key>`), it becomes the paper's `cite_key`, so exported `.bib` files agree with the user's
  LaTeX. It replaces a key the app generated or an earlier Zotero key (also when BBT changes it later), never
  one from a `.bib` import or set by hand (`papers.cite_key_source`), never the key of another Zotero item
  still mapped to the same paper (`zotero_items.cite_key`: the paper keeps the key it got first), and never
  another paper's key (case-insensitive); those cases are counted in the job log. Zotero's BibTeX (`include=bibtex`) is stored
  as `bibtex_source='zotero'` for non-arXiv items (key rewritten to `cite_key`).
* New papers from Zotero get `source='import'` and status `zotero_default_status` (setting chosen at
  connect: `to_read` default, or `done`); items tagged `to-read`/`toread`/`unread` → `to_read`,
  `read`/`done` → `done`. Status is only set on first import, never overwritten later.
* Mapping table `zotero_items(item_key PK, paper_id, version, collections JSON, cite_key, synced_at)` and
  `zotero_collections(key PK, name, parent_key, version, item_count)`. Items deleted or trashed in Zotero
  (or, on a full sync, missing from the listing) leave their collections like any removed item, so linked
  projects stop citing them (unless a local change is pending or another item of the paper is still in
  the collection), then unlink (papers stay).
* Linked collections: items in a project's collection → `project_papers` role `cite`.

**Push (job `zotero_push`, outbox table `zotero_outbox`, only when the key has write access).**
* Adding a paper to a linked project as `cite`: if it has a Zotero item → add the collection key to the
  item (`PATCH /items/<key>` with `If-Unmodified-Since-Version`; on 412 refetch and retry); else create an
  item in that collection — arXiv papers as `preprint` (title, creators, abstractNote, date, url,
  `archiveID: arXiv:<id>`, `repository: arXiv`, DOI `10.48550/arXiv.<id>`), venue-known papers as
  `conferencePaper`/`journalArticle`; include `extra: Citation Key: <cite_key>` so BBT pins the same key.
* Removing a paper from a project removes the collection from the item (never deletes Zotero items).
* An item the push finds deleted or in the trash is dropped as a pull would drop it (other linked projects
  stop citing the paper), then the add tries the paper's next item, an existing match, or a new item.
* Linking a project with `create: true` creates a collection named after the project.
* **Never write to the real Zotero library from tests or during development.**

**API.**
| method & path | body | response |
|---|---|---|
| GET `/api/zotero` | | *ZoteroStatus* `{connected, username, user_id, can_write, last_sync_at, last_sync_status, item_count, collection_count, default_status, pending_push, failed_push}` |
| POST `/api/zotero/connect` | `{api_key, default_status?: 'to_read'\|'done'}` | *ZoteroStatus* (validates the key; submits `zotero_sync`) |
| POST `/api/zotero/disconnect` | | *ZoteroStatus* (forgets key + mapping; papers stay) |
| GET `/api/zotero/collections` | | `[{key, name, parent_key, item_count, project_id}]` |
| POST `/api/projects/{id}/zotero` | `{collection_key}` or `{create: true}` | *Project* (`zotero_collection: {key, name}` added to *Project*) |
| DELETE `/api/projects/{id}/zotero` | | *Project* |
Job kinds `zotero_sync` (triggerable, scheduled) and `zotero_push` (submitted on changes; scheduled
retry while pending). `projects.zotero_collection_key` column. *PaperDetail* gains `zotero_key` and a
"Open in Zotero" link (`https://www.zotero.org/<username>/items/<key>`).
