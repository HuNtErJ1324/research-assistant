# HTTP API

All JSON. Shapes are the Pydantic models in `backend/research_assist/models.py` (named in *italics*).
Errors: `{"detail": "..."}` with 4xx/5xx. Long operations return a *Job* with status 202; poll
`GET /api/jobs/{id}` until `status` is `succeeded` or `failed` (the job's `result` holds the payload).
Every route is behind the checks in docs/ARCHITECTURE.md "Auth" (`RA_AUTH`): 421 for a `Host` that isn't
this server, 403 for an identity the mode refuses or a cross-site browser request (a write whose `Origin`
isn't this site, or an `/api` read embedded by or fetched from another site), and with `RA_AUTH=token` 401
(`WWW-Authenticate: Bearer`) without a valid token: send `Authorization: Bearer <token>`, or sign in once in
the browser (`GET /?token=<token>` or the form at `/auth/login`, which set an HttpOnly cookie; `/auth/logout`
clears it).

Paper ids may contain `/` (old arXiv ids): clients `encodeURIComponent` them; the server routes
`/api/papers/{paper_id:path}`.

## System (`routes/system.py`)
| method & path | body | response |
|---|---|---|
| GET `/api/health` | | `{ok, version}` |
| GET `/api/me` | | *Me* (`via`: how this request got in; `auth`: the server's `RA_AUTH` mode) |
| GET `/api/status` | | *SystemStatus* (`auth_mode`; `claude`: *ClaudeStatus* `missing`\|`signed_out`\|`no_connector`\|`ready`; `in_container`; `demo`: *DemoStatus* while the sample library is loaded, else null) |
| POST `/api/claude/check` | | *ClaudeStatus*: asks the harness again (`claude auth status`); when the harness is signed in but the alphaXiv connector failed last time, starts an `alphaxiv_sync` to test it (`job_id`) |
| POST `/api/demo/seed` | | *DemoSeedResult*: loads the sample library (demo.py) and starts `embed` / `passages_embed` for it; 409 while it is loaded |
| POST `/api/demo/clear` | | *DemoClearResult*: removes the sample library (demo.py), keeping papers alphaXiv, Zotero or your own projects also have (`kept`) |
| GET `/api/settings` | | *AppSettings* |
| PUT `/api/settings` | *SettingsPatch* (partial) | *AppSettings*; a new `timezone` also re-dates a loaded sample library (`demo.follow_timezone`) |
| GET `/api/jobs?limit=&kind=&status=` | | *Job*[] newest first |
| GET `/api/jobs/{id}` | | *Job* |
| POST `/api/jobs/{kind}` | | *Job* (202): the kind's queued job if one is waiting, else a new one (queued behind a running job of that kind, which it follows). kinds: `alphaxiv_sync`, `alphaxiv_outbox`, `enrich`, `embed`, `github_refresh`, `interests_seed`, `interests_suggest`, `brief`, `maintenance`, `zotero_sync`, `zotero_push`, `bibtex_fill`, `fulltext`, `passages_embed`, `alphaxiv_notes_sync`, `sources_sync`. Kinds that only run through the agent harness (`alphaxiv_sync`, `alphaxiv_outbox`, `alphaxiv_notes_sync`, `interests_seed`, `interests_suggest`) answer **503** with what to do, and start nothing, while the harness is missing or not signed in. `fulltext` started here also fetches the sample library's PDFs (`include_sample`) |

## Papers (`routes/papers.py`, core)
| method & path | body / query | response |
|---|---|---|
| GET `/api/papers` | `q`, `project` (project id), `status` (repeatable or comma list; default all except `inbox` and `archived`; `status=all` for everything), `folder` (folder_id), `tag`, `source`, `mode`=`hybrid`\|`keyword`\|`semantic` (default hybrid), `sort`=`relevance`\|`added`\|`published`\|`priority`\|`status_changed`\|`title` (default: relevance when `q`, else `added`), `order`=`desc`\|`asc`, `limit` (≤200, default 50), `offset` | *PaperList* |
| POST `/api/papers` | *AddPaperRequest* | *PaperDetail* (201 created, 200 if it already existed — an `inbox` paper is promoted to the requested status) |
| POST `/api/papers/bulk` | *BulkPatch* | *BulkResult* |
| POST `/api/import` | *ImportRequest* | *ImportResult* |
| GET `/api/tags` | | *TagCount*[] |
| GET `/api/folders` | | *FolderInfo*[] |
| GET `/api/papers/{id}` | | *PaperDetail* |
| PATCH `/api/papers/{id}` | *PaperPatch* | *PaperDetail* |
| DELETE `/api/papers/{id}` | | 204 — removes the local row only (never touches alphaXiv) |

Search semantics: `mode=hybrid` fuses FTS5 BM25 (title/authors/abstract/notes/tags/overview) and
embedding cosine similarity with reciprocal-rank fusion; `keyword` = FTS only; `semantic` = embeddings
only. A paper is a semantic match only when its similarity clears the model's calibrated cutoff
(`embeddings.match_cutoff`: an absolute floor, close to the best hit, and above the library's typical
similarity), so unrelated nearest neighbours never count; hybrid results are the keyword matches plus
those semantic matches under every `sort`, and `total` counts exactly that set. Query syntax: plain words (AND-ish, prefix-matched), `"exact phrase"`; user input is sanitised —
FTS syntax errors never surface as 500s. `snippet` contains `<mark>` tags around keyword matches and is
otherwise HTML-escaped.

## alphaXiv (`routes/alphaxiv.py`)
| method & path | body / query | response |
|---|---|---|
| GET `/api/papers/{id}/overview` | `refresh=true` to refetch | *Overview* (fetches from alphaXiv on first call, ~10 s; 404 if alphaXiv has no report; concurrent requests for one paper share one fetch) |
| POST `/api/papers/{id}/ask` | *AskRequest* | *PaperQA* with status `running` (answer appears in `GET /api/papers/{id}`'s `qa`, or poll the job: `PaperQA` fields + `job_id`). A server restart fails questions still `running` at startup. **503**, recording nothing, while the harness is missing or not signed in |
| POST `/api/discover` | *DiscoverRequest* | *DiscoverResponse* (synchronous, 10–40 s; cached 6 h per request) |
| GET `/api/discover/feed?kind=hot\|for_you&limit=30` | | *DiscoverResponse* (ids enriched with arXiv metadata; one fetch of 200 ids per kind, cached 1 h, serves every `limit`) |
| POST `/api/discover/save` | `{arxiv_id, status?: "to_read", push_to_alphaxiv?: true}` | *PaperDetail* — adds a discovered paper to the library |

At most 2 agent runs go at once (e.g. the brief and a question). The synchronous routes above (overview,
discover, feed) wait at most 20 s for one to finish, then answer **503** with `Retry-After: 30` and a
"the agent is busy" detail instead of hanging.

## Briefs (`routes/briefs.py`)
| method & path | body | response |
|---|---|---|
| GET `/api/briefs?limit=30` | | *BriefSummary*[] newest first |
| GET `/api/briefs/today` | | *Brief* for today's date, or 404 `{detail}` when none exists yet |
| GET `/api/briefs/{date}` | | *Brief*. On a `ready` brief, `error` explains why it is reduced: for `kind: "fallback"` why the AI writer was not used; for `kind: "ai"` that no alphaXiv search succeeded, so no new papers were searched (never set when `brief_new_count` is 0) |
| POST `/api/briefs/generate` | *GenerateBriefRequest* | *Job* (202). While running, `GET /api/briefs/{date}` returns a *Brief* with `status: "running"`. `force` replaces a ready brief but keeps the items that have feedback (hidden from the brief, still in the paper's `brief_mentions` and the learning signals; reused if the new brief picks the same paper) and every suggested paper the user touched |
| POST `/api/briefs/items/{item_id}/feedback` | *FeedbackRequest* | *BriefItem*. `saved` → paper `inbox`→`to_read` (+ alphaXiv push); `dismissed` → `inbox` paper → `archived`; `up`/`down` are learning signals |
| GET `/feed/briefs.atom` | | Atom feed of the last 14 ready briefs (rendered markdown → HTML) |

## Signals (`routes/signals.py`)
| method & path | body | response |
|---|---|---|
| GET `/api/interests` | | *Interest*[] (active first, then by weight desc) |
| POST `/api/interests` | *InterestCreate* | *Interest* (source `manual`) |
| PATCH `/api/interests/{id}` | *InterestPatch* | *Interest* |
| DELETE `/api/interests/{id}` | | 204 |
| GET `/api/github` | | *GithubStatus* |
| POST `/api/github/connect` | *GithubConnectRequest* | *GithubStatus* (validates the token by calling GitHub `/user`; 400 on failure) — then submits `github_refresh` |
| POST `/api/github/device/start` | | *GithubDeviceStart* (404 when `RA_GITHUB_CLIENT_ID` unset). Server polls GitHub in the background; `GET /api/github` flips to connected |
| POST `/api/github/disconnect` | | *GithubStatus* (forgets the stored token; keeps nothing secret) |
| PATCH `/api/github/projects/{owner}/{repo}` | *GithubProjectPatch* | *GithubProject* |

## Projects, BibTeX, Zotero
Specified in [PROJECTS.md](PROJECTS.md) ("API additions" and "Zotero sync → API"): `/api/projects*`
(`routes/projects.py`, incl. `/api/papers/{id}/bibtex*`) and `/api/zotero*` + `/api/projects/{id}/zotero`
(`routes/zotero.py`). Implementation notes: `PUT /api/papers/{id}/bibtex` → 409 duplicate key / 422
unparsable; `POST /api/projects/{id}/papers` accepts library papers only (new ones go through
`/import`); `GET /api/papers?project=<unknown>` → 404; Zotero routes return 400 when Zotero isn't
connected or the key can't write, 409 when a collection is already linked to another project, 502 when
Zotero refuses a write.

## Search everything, documents, full text, sources
Specified in [SOURCES.md](SOURCES.md) ("HTTP API"): `/api/search` (papers + passages + documents at once),
`/api/passages`, `/api/documents*` (`routes/documents.py`; synced documents are read-only: PATCH/DELETE →
409), `/api/papers/{id}/text*` and `/api/fulltext` (`routes/fulltext.py`, included before
`routes/papers.py`), `/api/sources*` (`routes/sources.py`). `GET /api/papers/{id}` adds `annotations`,
`full_text` and `documents`; `GET /api/projects/{id}` adds `documents`.

## MCP (`mcp_server.py`)
| method & path | body | response |
|---|---|---|
| POST `/mcp` | JSON-RPC (Model Context Protocol, Streamable HTTP; stateless, JSON responses) | tools for coding agents — see [MCP.md](MCP.md). Same auth checks as `/api` |
