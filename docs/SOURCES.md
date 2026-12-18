# Everything in one place: annotations, full text, documents, sources

Goal: everything about the user's research is searchable in the app and readable by coding agents (MCP).
Adds four kinds of content to the library and projects:

| content | where it comes from | stored in |
|---|---|---|
| **annotations** — highlights and notes on papers | Zotero child notes + PDF annotations; alphaXiv highlights/notes | `paper_annotations` (mirrors, read-only) |
| **full text** of papers | arXiv PDF (`arxiv.org/pdf/<id>`), else the PDF stored in Zotero | `paper_texts` + `chunks` |
| **documents** — research writing | notes written in the app or by an agent; Google Docs/Drive files; LaTeX/markdown files from git (Overleaf, GitHub); standalone Zotero notes | `documents` (+ `chunks`) |
| **sources** — where synced documents come from | Google Drive folder/file the user picks; a git URL | `doc_sources` |

Privacy: nothing is pulled from Drive or git unless the user adds that folder/file/repo as a source. The
whole Drive is never listed. Git tokens live in the secrets file (`config.write_secret`), never in the DB.

## Schema — `migrations/011_sources.sql`
See the file. Summary:
- `paper_annotations(id, paper_id→papers CASCADE, source zotero|alphaxiv, external_id, kind note|highlight,
  text, comment, color, location, created_at, updated_at, synced_at, UNIQUE(source, external_id))`
- `papers.annotations TEXT` — plain text of all the paper's annotations, maintained by
  `annotations.refresh_paper_text(paper_id)`; `papers_fts` gains an `annotations` column (7th, weight 1.5).
- `zotero_attachments(key, parent_key, content_type, link_mode, filename, md5, version, synced_at)`
- `doc_sources(id, kind gdrive|git, ref, name, project_id→projects SET NULL, options JSON, enabled,
  state JSON, last_sync_at, last_status, last_error, created_at, UNIQUE(kind, ref))`
- `documents(id, kind note|gdoc|latex|file|zotero_note, source_id→doc_sources CASCADE, external_id, title,
  body, format markdown|text|latex|bibtex, url, project_id→projects SET NULL, origin, created_at,
  updated_at, modified_at)`; unique `(source_id, external_id)` for synced files and `external_id` for
  zotero_note; `documents_fts(title, body)` kept by triggers.
- `document_papers(document_id, paper_id, relation about|cites|mentions)`
- `paper_texts(paper_id PK, status ready|failed|unavailable, source arxiv|zotero, pages, chars, error,
  attempts, fetched_at)`
- `chunks(id, paper_id | document_id (exactly one), seq, page, text, vector BLOB)` + `chunks_fts(text)`.

## Modules and interfaces

### `passages.py` — chunk store + passage search (integrator)
```python
CHUNK_CHARS = 1400          # target size; split on paragraph/sentence boundaries, ~150 chars overlap
chunk_pages(pages: list[str]) -> list[tuple[int | None, str]]    # (1-based page or None, text)
replace_paper_chunks(paper_id: str, pages: list[str]) -> int     # pages = PDF page texts; returns chunk count
replace_document_chunks(document_id: int, text: str) -> int
delete_chunks(*, paper_id: str | None = None, document_id: int | None = None) -> None
search(q, *, paper_id=None, document_id=None, project_id=None, kind: "paper"|"document"|None=None,
       mode="hybrid", limit=10, offset=0) -> PassageList   # FTS bm25 + chunk vectors, RRF like search.py
paper_pages(paper_id, first: int, last: int) -> list[tuple[int, str]]   # reassembled page text
embed_pending(limit: int | None = None, progress=None) -> int   # vectors for chunks without one
```
Job `passages_embed` — embed chunks without vectors (chained by fulltext / documents / sources).

### `documents.py` — documents (integrator)
```python
create_note(req: DocumentCreate, *, origin="ui") -> Document
update_note(doc_id, patch: DocumentPatch, *, origin="ui") -> Document        # notes only (else DocumentReadOnly)
delete_note(doc_id) -> None
upsert_synced(*, kind, source_id: int | None, external_id: str, title, body, format, url, project_id,
              origin, modified_at) -> tuple[int, bool]       # (doc id, changed) — re-chunks when body changed
delete_synced(source_id: int, keep_external_ids: set[str]) -> int   # drop files gone from the source
get_document(doc_id) -> Document | None
list_documents(q=None, *, kind=None, project_id=None, source_id=None, limit=50, offset=0) -> DocumentList
link_papers(doc_id, paper_ids, relation) / set_papers(doc_id, paper_ids, relation)
cited_papers(text: str, fmt: str) -> list[str]     # library ids cited by a LaTeX/BibTeX/markdown body
search_all(q, limit=8) -> SearchAll                # papers + passages + documents in one call
```

### `annotations.py` — annotations (integrator)
```python
replace_for_paper(paper_id, source, items: list[dict]) -> int   # alphaXiv: full set per paper
upsert(c, paper_id, source, external_id, **fields) / delete_external(c, source, external_ids)
refresh_paper_text(paper_id)                         # rebuild papers.annotations
for_paper(paper_id) -> list[PaperAnnotation]
parse_alphaxiv_notes(text: str) -> list[dict]        # get_paper_notes output → items
```
Job `alphaxiv_notes_sync` — `list_annotated_papers` (all pages) then `get_paper_notes` for papers whose
`last annotated` date changed; chained after `alphaxiv_sync`. Zotero notes/annotations/attachments are
pulled by `zotero_sync` itself (a second listing of child items with its own `children_version`).

### `fulltext.py` — paper full text (worker A)
Job `fulltext` (args `{paper_ids?: [...], force?: bool, include_sample?: bool}`): for library papers (status not inbox, plus
any id passed explicitly) without a `paper_texts` row (or failed with attempts < 3, or force): download
the PDF (arXiv: `https://arxiv.org/pdf/<id>`, ≥3 s between arXiv requests; non-arXiv papers: the
Zotero-stored PDF via `GET /users/<uid>/items/<attachmentKey>/file`), extract per-page text with
`pdftotext -enc UTF-8 <pdf> -` (pages split on `\f`), `passages.replace_paper_chunks`, write `paper_texts`,
then chain `passages_embed`. PDFs are not kept. No PDF / not a PDF → status `unavailable`.
Chained after `alphaxiv_sync` (new papers), `zotero_sync` (new papers or attachments) and paper additions
(`importer.add_paper`); scheduler daily at 03:30. Built: arXiv papers fall back to their Zotero PDF; ≤200
papers per run, the rest in a chained follow-up; a run stops asking arXiv after 3 consecutive outages;
without `pdftotext` the job fails before downloading anything; a failed forced refetch keeps the indexed
text. The sample library's papers are left to a run started by hand (`include_sample`, which
`POST /api/jobs/fulltext` sets: Settings → Full text → Fetch missing full texts); *FullTextStatus*
`sample_due` counts them. Tests never download a PDF (conftest `no_pdf_downloads`).
```python
fetch_one(paper_id, *, force=False) -> PaperTextInfo     # used by POST /api/papers/{id}/text/fetch inline
status() -> FullTextStatus
text_info(paper_id) -> PaperTextInfo | None
```

### `sources.py` + `drive.py` + `routes/sources.py` — Drive and git sources (worker B)
- `drive.py`: Google Drive through the agent harness's claude.ai connector (`claude -p`), same relay
  pattern as `alphaxiv.call_tools` (reuse `alphaxiv._relay_prompt/_match/_canon/_call_key`, tool prefix
  `mcp__claude_ai_Google_Drive__`): `search_files` with `'<folderId>' in ancestors and trashed = false`
  (all pages, `excludeContentSnippets: true`), `get_file_metadata` for a single-file source,
  `read_file_content` for each new/changed supported file (Docs, Slides, Sheets, PDF, docx, text/*).
  A changed file = new id or different `modifiedTime`. Documents: kind `gdoc` (Google-native) or `file`,
  format `text`, url = viewUrl, modified_at = modifiedTime.
- git: `git clone --depth 1 [--branch b]` into `<data>/sources/<id>` (then `git fetch --depth 1` +
  `reset --hard` on later syncs). Credentials: github.com → `gh auth token` (x-access-token); others →
  secret `doc_source_<id>_token` as the password with user `git` (Overleaf). Files: `*.tex`, `*.bib`,
  `*.md`, `*.txt` (≤ 1 MB each, skip `.git/`), or the source's `include` globs. kind `latex` for .tex/.bib
  (format latex/bibtex), else `file` (markdown/text). url: github.com blob URL when the remote is GitHub.
  After storing, `documents.set_papers(doc, documents.cited_papers(body, fmt), "cites")`.
- Job `sources_sync` (args `{source_id?}`), every sync_interval_hours while a source is enabled; on add,
  and on PATCH when branch / include / token change or the source is re-enabled.
- Built: a Drive folder keeps the 500 most recently modified supported files; an unreadable Drive file is
  skipped (its last copy kept) and named in `last_error` while the sync still succeeds. git runs with no
  global config, credential helpers, hooks or symlinks; the token reaches git only through a throwaway
  `GIT_ASKPASS` helper's environment; GitHub falls back to the app's GitHub connection, then `gh auth
  token`. A URL with an embedded password/token is refused (422: use the token field). Duplicate source
  (same kind + ref) → 409. Citation links are re-checked on every git sync; Drive documents get none.
- Secrets: never log or return tokens; `DocSource.has_token`.

### MCP (`mcp_server.py`, integrator) — new tools
`search_everything`, `search_passages`, `read_paper`, `list_documents`, `read_document`, `save_note`,
`get_research_profile`; `get_paper` gains annotations and full-text info; `search_library` gains `folder`.

## Models (`models.py`)
`PaperAnnotation`, `PaperTextInfo`, `PaperDetail.annotations`, `PaperDetail.full_text`, `DocumentKind`,
`DocumentFormat`, `DocumentRef`, `DocumentSummary`, `Document`, `DocumentCreate`, `DocumentPatch`,
`DocumentList`, `DocumentPaper`, `DocSource`, `DocSourceCreate`, `DocSourcePatch`, `Passage`,
`PassageList`, `SearchAll`, `PageText`, `PaperTextPages`, `FullTextStatus`, `Project.documents`.

## HTTP API
| method & path | body / query | response |
|---|---|---|
| GET `/api/search` | `q`, `limit` (≤20, default 8) | *SearchAll* — papers, passages, documents |
| GET `/api/passages` | `q`, `paper`, `document`, `project`, `kind`=`paper`\|`document`, `limit` (≤50), `offset` | *PassageList* |
| GET `/api/documents` | `q`, `kind`, `project`, `source`, `limit` (≤200), `offset` | *DocumentList* (newest first, or relevance with `q`) |
| POST `/api/documents` | *DocumentCreate* | *Document* (201; kind `note`) |
| GET `/api/documents/{id}` | | *Document* |
| PATCH `/api/documents/{id}` | *DocumentPatch* | *Document* (409 for synced documents) |
| DELETE `/api/documents/{id}` | | 204 (409 for synced documents) |
| GET `/api/papers/{id}/text` | `pages` (`3`, `3-5`, `7-`, `-4`, `all`; default all) | *PaperTextPages* (404 when no text; 422 bad spec or a start past the last page) |
| POST `/api/papers/{id}/text/fetch` | `force` (refetch a ready text) | *PaperTextInfo* (fetches now, synchronous; retries failed/unavailable without `force`) |
| GET `/api/fulltext` | | *FullTextStatus* |
| GET `/api/sources` | | *DocSource*[] |
| POST `/api/sources` | *DocSourceCreate* | *DocSource* (201; 409 duplicate; 422 credentials in the URL) — submits `sources_sync` |
| PATCH `/api/sources/{id}` | *DocSourcePatch* | *DocSource* |
| DELETE `/api/sources/{id}` | | 204 — deletes its documents (and the git checkout) |
| POST `/api/sources/{id}/sync` | | *Job* (202) |
`GET /api/papers/{id}` (*PaperDetail*) now carries `annotations` and `full_text`; `GET /api/projects/{id}`
(*Project*) carries `documents` (*DocumentSummary*[] of the project). Job kinds added: `fulltext`,
`passages_embed`, `alphaxiv_notes_sync`, `sources_sync`.

## UI (frontend)
- **Search** (`/search?q=`): one box over everything — papers, passages (with page numbers, linking to
  the paper's text at that page), documents. The top bar's search goes here.
- **Paper page**: "Your highlights & notes" (source badge, color swatch, location, comment); "Full text"
  status with a reader (page list, `?page=` deep link) and fetch-now button.
- **Notes** (`/notes`): documents list with kind/project filters and search; note editor (markdown,
  autosave via `useAutosave`, linked papers, project); read-only viewer for synced documents with a link
  to the original.
- **Project page**: Documents section (notes + synced manuscripts), "New note", "Add source".
- **Settings → Sources**: Drive folders/files and git repos (add by pasting a link; token field for
  Overleaf), sync status, sync now, remove; full-text indexing status.
