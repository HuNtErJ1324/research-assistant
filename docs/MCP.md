# MCP server for coding agents

The server also speaks the [Model Context Protocol](https://modelcontextprotocol.io), so coding agents
(Codex, Claude Code, T3 Code, Cursor, …) can reach all of your research while they work: the library and
its full texts, your Zotero/alphaXiv highlights, notes, Google Docs and LaTeX sources (docs/SOURCES.md),
BibTeX, and the daily brief, and save what they find back as notes. It is the same process and database as
the web app — nothing extra to run.

**Endpoint:** `http://127.0.0.1:8484/mcp` on the machine running the server (Docker or not), or
`https://<this-host>.<tailnet>.ts.net:8484/mcp` from your other devices when the server is published with
`tailscale serve`. Streamable HTTP, stateless, JSON responses.

**Auth:** the same checks as the web app (docs/ARCHITECTURE.md "Auth"), per `RA_AUTH`: `local` (the
default) allows clients on the server's own machine; `none` (Docker, published on 127.0.0.1) allows every
client that can connect; `tailscale` needs your Tailscale identity (added by `tailscale serve` for your own
devices); `token` needs `Authorization: Bearer <token>` (`research-assist token` prints it). Browsers on
other sites are refused (Origin / Host checks).

## Connect an agent
On the server's own machine use `http://127.0.0.1:8484/mcp`; from another device on your tailnet, use
`https://<host>.<tailnet>.ts.net:8484/mcp` instead.
```bash
# Claude Code
claude mcp add --transport http --scope user research-assist http://127.0.0.1:8484/mcp
# ... with RA_AUTH=token
claude mcp add --transport http --scope user research-assist http://<host>:8484/mcp \
  --header "Authorization: Bearer <token>"

# Codex: ~/.codex/config.toml
[mcp_servers.research-assist]
url = "http://127.0.0.1:8484/mcp"
tool_timeout_sec = 180          # discover_papers / ask_paper / get_paper_overview can take a minute

# Clients that only speak stdio
npx -y mcp-remote http://127.0.0.1:8484/mcp
```

## Tools (`backend/research_assist/mcp_server.py`)
| tool | what it does |
|---|---|
| `get_research_profile()` | start here: interests, current GitHub work, projects, library counts, reading now / recently finished, recent notes, folders, tags, document sources |
| `search_everything(query, limit)` | one search over papers (incl. notes and highlights), passages in full texts and documents (with PDF pages), and documents |
| `search_passages(query, paper, project, kind, limit)` | passage search (≈1,400-character chunks) inside paper full texts and documents; paper passages carry their PDF page |
| `read_paper(paper, pages)` | a paper's full text page by page (`"5"`, `"3-7"`, `"12-"`; ~60k characters per call); the first read fetches and indexes the PDF (arXiv or your Zotero PDF) |
| `list_documents(query, kind, project, paper, limit)` / `read_document(document_id, offset)` | notes, Google Docs/Drive files, LaTeX/BibTeX from git (Overleaf, GitHub), standalone Zotero notes |
| `save_note(body, title, project, paper_ids, document_id, append)` | write a markdown note (new, appended to, or replaced), linked to a project and papers |
| `search_library(query, status, project, tag, mode, limit)` | hybrid keyword + semantic search over the library (empty query = recently added). `status`: `library` (default: not inbox/archived), `all`, or a comma list |
| `get_paper(paper)` | full record: abstract, status, rating, tags, notes, your Zotero/alphaXiv highlights, full-text status, documents about or citing it, projects, cite key, venue, earlier Q&A, brief reasons |
| `list_projects(status)` / `get_project(project, include_abstracts)` | projects with repos; one project's `cite` and `related` papers with cite keys and notes |
| `suggest_for_project(project, limit)` | library papers most similar to a project but not in it |
| `get_bibtex(paper_ids \| project, role)` | `.bib` text with stable cite keys (DBLP versions when known) |
| `get_reading_brief(date)` | the daily brief's picks and reasons |
| `discover_papers(query, keywords, prioritize)` | alphaXiv search beyond the library (10–40 s, cached 6 h); flags papers already saved |
| `get_paper_overview(paper, refresh)` | alphaXiv's AI report (markdown), cached after the first fetch |
| `ask_paper(paper, question, wait_seconds)` | question answered from the PDF via alphaXiv; waits up to `wait_seconds`, else the answer lands in `get_paper` later |
| `add_paper(ref, status, tags, project, role, note)` | save a paper (arXiv id / URL / DOI / title), optionally into a project |
| `add_to_project(project, refs, role, note)` | attach papers (adding new ones as `to_read`) as `cite` or `related`; returns cite keys |
| `update_paper(paper, status, add_tags, remove_tags, priority, append_note)` | edit a paper; notes are appended, never replaced |
| `create_project(name, description, repos)` | new project, optionally linked to GitHub repos |

A **paper** is an arXiv id (`2401.12345`, any version/URL form) or the id search returns. A **project** is
its id, slug, name, or a linked GitHub repo (`owner/repo` or any github.com / git@ URL) — so an agent can
pass its working repo's remote. `get_paper_overview` and `ask_paper` also accept arXiv papers outside the
library: they get a hidden `inbox` row (not in the library, never pushed to alphaXiv); so does `read_paper`.

## Side effects
Writes are the same operations as the UI: history events record origin `mcp` (shown on the paper page);
additions and status changes are pushed to alphaXiv when two-way sync is on (`add_to_project` does not push
the papers it adds); project membership changes go to a linked Zotero collection. `save_note` only edits
notes (origin `mcp`); documents mirrored from Drive, git or Zotero are read-only. Nothing is ever written to
Google Drive, Overleaf or Zotero notes. `discover_papers`,
`get_paper_overview` and `ask_paper` use the server's agent runs (at most 2 at once); they wait up to 60 s
for a free one, then return a "the agent is busy — try again in a minute" error.
