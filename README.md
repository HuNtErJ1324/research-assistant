<img src="assets/icon.svg" width="64" height="64" alt="">

# Research Assist

A self-hosted research hub: paper library, full texts, highlights, notes and drafts, plus a daily reading
brief, running on your own computer or server. It keeps every paper you've saved, everything you highlighted
or wrote about them, and your Google Docs and LaTeX drafts in one searchable place. Each morning it tells you
what to read next based on your interests and what you're building. It keeps per-project citation libraries
in step with Zotero, and opens all of it to coding agents over MCP.

![The Today page: a daily brief with one paper to read in depth, quick reads and new papers](docs/today.webp)

## Quick start

With [Docker](https://docs.docker.com/get-docker/):

```bash
git clone https://github.com/HuNtErJ1324/research-assistant
cd research-assistant
docker compose up
```

The first run builds the image (a few minutes, about 1.3 GB); later runs reuse the build cache and start in
seconds. When the log says **Research Assist is ready**, open **http://localhost:8484**. The first start
loads a **sample library**: 31 real arXiv papers, with made-up reading history, notes, highlights, projects
and three daily briefs, so every page has something to show. Nothing is needed to explore it: no account,
API key or sign-in. When you're ready, connect your own accounts (below) and remove the sample from the
banner at the top of each page.

The image has everything: the server and web app, background jobs, the MCP server, pdftotext, git, the
agent harness (Claude Code) and the embedding model for semantic search. Your data lives in the
`research-assist-data` volume, so `docker compose down` and `up` keep it (`down -v` deletes it). To update,
`git pull` and run `docker compose up` again. Every `up` builds the image before it starts, so you always
run the code you pulled: only what changed is rebuilt (the dependencies and the embedding model stay
cached), which takes seconds when nothing did. That build checks Docker Hub for the base images, so it
needs a network connection; offline, `docker compose up --no-build` starts the image you already built.
`PORT=9000 docker compose up` uses another port (PowerShell: `$env:PORT=9000; docker compose up`; or put
`PORT=9000` in a `.env` file next to `compose.yaml`).

**Without Docker** you need [uv](https://docs.astral.sh/uv/getting-started/installation/) and
[Node.js](https://nodejs.org) 20.19+ or 22.12+ (the current LTS is a good choice) to build the web app
once:

```bash
git clone https://github.com/HuNtErJ1324/research-assistant
cd research-assistant
uv run --project backend research-assist up
```

`up` builds the web app if it is missing or out of date, starts the server on http://localhost:8484 and opens
your browser. It works on Linux, macOS and Windows. Optional tools it uses when it finds them: the agent
harness ([Claude Code](https://claude.com/claude-code), for alphaXiv and the AI features), `pdftotext` from
poppler (full-text search; `apt install poppler-utils`, `brew install poppler`) and `git` (git document
sources). `up --port 9000`, `--no-browser`; data goes to `data/` in the repository.

![Library search: "generating images in fewer steps" finds the diffusion and flow-matching papers by meaning](docs/library.webp)

## What it does
- **Library**: every paper from alphaXiv (all folders), Zotero, imports and brief suggestions, deduplicated
  by arXiv id or DOI. Reading status (inbox → to read → reading → done / archived), priority, rating, tags,
  notes. **Search** is hybrid: full-text (title, authors, abstract, notes, tags, AI overview) fused with
  semantic similarity from a local embedding model, so "reward hacking in agents" finds papers that never use
  those words.
- **Daily brief** (07:00 by default): an agent reads your interests, active research projects, GitHub
  work, backlog and past feedback, searches alphaXiv for the last ~10 days, and picks one paper to read in
  depth, a few quick reads and a handful of genuinely new papers, each with a specific reason and takeaways.
  👍/👎/save/dismiss feed the next brief. Also published as an Atom feed (`/feed/briefs.atom`). Without
  the agent harness it still writes a simple brief from your backlog.
- **alphaXiv two-way sync**: the library mirrors your alphaXiv folders every few hours, and marking a paper
  *reading* or *done* here moves it between Want to read / Reading / Completed on alphaXiv (toggle in
  Settings). Discover searches alphaXiv and its For You / Hot feeds; every paper has the alphaXiv AI overview
  on demand and **Ask this paper** (answers grounded in the PDF).
- **Research projects**: a project has a description, linked GitHub repos and papers marked *cite* or
  *related*. Each exports a `.bib` with stable cite keys (published versions from DBLP when they exist,
  otherwise arXiv). Projects steer the brief.
- **Zotero sync**: your whole Zotero library is imported (incrementally) and searchable; Better BibTeX
  citation keys are kept so `.bib` exports match your LaTeX; each project can link to a Zotero collection,
  and new citations are added to it. Zotero items are never deleted.
- **Everything in one place** ([docs/SOURCES.md](docs/SOURCES.md)): the full text of every paper (arXiv PDF,
  or the PDF stored in Zotero), split into page-numbered passages; your Zotero notes and PDF annotations and
  your alphaXiv highlights, shown on each paper and searchable; **Notes** you or an agent write here; Google
  Drive folders and files and git repositories (Overleaf, GitHub: LaTeX, BibTeX, markdown) that you add as
  sources, mirrored read-only and linked to the library papers they cite. **Search** (`/search`) looks across
  all of it at once.
- **MCP server for coding agents**: `/mcp` gives coding agents tools to search everything above, read
  papers page by page, pull a project's BibTeX and save findings as notes ([docs/MCP.md](docs/MCP.md)).
- **GitHub**: what you're actively working on (recent commits and PRs across your repos, summarised) feeds
  your interests and the brief.

![A research project: description, linked repos, papers to cite and a BibTeX export](docs/project.webp)

## Connect your accounts

Everything is optional; each connection turns on the features that need it. Settings → Connections shows
what is connected and what to do next.

**Agent harness** (alphaXiv sync, Discover, the AI brief, AI overviews, Ask this paper, Drive sources).
These are agent runs in an agent harness on the server. The harness is
[Claude Code](https://claude.com/claude-code)'s CLI; it reaches alphaXiv and Google Drive through its
claude.ai connectors, so there is no API key to paste: sign it in once with a Claude account (a paid plan).

- Docker: `docker compose exec -it research-assist claude`, then type `/login` and open the link it shows.
  The login is kept in the data volume.
- Without Docker: run `claude` in a terminal as the user that runs Research Assist, then `/login`.
- On [claude.ai → Settings → Connectors](https://claude.ai/settings/connectors), enable **alphaXiv** (and
  **Google Drive** if you want Drive sources).
- Settings → Connections → Agent harness → **Check again**. Your alphaXiv library syncs right away.

**Zotero**: Settings → Connections → Zotero, paste an API key from
[zotero.org/settings/keys](https://www.zotero.org/settings/keys) ("Allow library access"; add "Allow write
access" to let projects add their citations to a Zotero collection).

**GitHub**: Settings → Connections → GitHub. Paste a personal access token (a fine-grained, read-only token
is enough; add private repositories only if you want them summarised), or use the server's `gh` login when
the GitHub CLI is signed in there. "Sign in with GitHub" appears when you set `RA_GITHUB_CLIENT_ID` to the
client id of your own GitHub OAuth app with device flow enabled.

**Google Drive and git**: Settings → Sources. Paste a Drive folder or file link (read by the agent harness
through its Google Drive connector) or a git URL (Overleaf, GitHub; a token field is there for private
repositories).

## Use it from coding agents (MCP)

Any MCP client can connect to `http://127.0.0.1:8484/mcp` (Streamable HTTP); [docs/MCP.md](docs/MCP.md)
shows the setup for each agent. The tools search the library, notes and documents, read paper passages,
return a project's BibTeX and save notes. With `RA_AUTH=token`, have the agent send the header
`Authorization: Bearer <token>` (`research-assist token` prints it).

## Configuration

Preferences (timezone, brief time, models, sync interval, two-way sync, semantic search) are in Settings.
Server options are environment variables: in `docker.env` next to `compose.yaml` for Docker, or in `.env` at
the repository root otherwise. The most useful ones:

| Variable | Default | |
|---|---|---|
| `RA_AUTH` | `local` (`none` in Docker) | who may use the server: see Deploy below |
| `RA_TIMEZONE` | this machine's zone | the day the brief belongs to; until you set one, the web app adopts your browser's |
| `RA_DEMO` | `1` | `0`: don't load the sample library into an empty database |
| `RA_PORT`, `RA_HOST` | `8484`, `127.0.0.1` | where `serve` and `up` listen |
| `RA_DATA_DIR` | `data/` (`/data` in Docker) | database, secrets, model cache |
| `RA_CLAUDE_BIN` | `claude` on PATH | the agent harness binary (Claude Code) |
| `RA_PUBLIC_URL` | | the address other devices use (links in the Atom feed and sign-in links) |
| `RA_GITHUB_CLIENT_ID` | | enables "Sign in with GitHub" |

All of them are listed in [backend/research_assist/config.py](backend/research_assist/config.py). The sample
library can be removed from its banner, with `research-assist demo clear` (in Docker:
`docker compose exec research-assist research-assist demo clear`), and loaded again from the empty Today
page or with `demo seed`.

## Deploy: always on, from your other devices

By default only the computer that runs Research Assist can open it. Pick one way to open it to your other
devices; `RA_AUTH` decides who gets in, and the Host, cross-site and framing checks apply in every mode.

| `RA_AUTH` | Who gets in | Use it for |
|---|---|---|
| `local` | requests from this machine only | the default for `up` and `serve` |
| `token` | anyone with the access token (a sign-in link sets a cookie; agents send `Authorization: Bearer`) | your home network |
| `tailscale` | your Tailscale login (and logins listed in Settings → Access), through `tailscale serve` | your devices anywhere, over your tailnet |
| `none` | anyone who can connect | Docker, where the port is published on 127.0.0.1 only; refused on other binds |

**Linux server with systemd**, optionally published to your tailnet:

```bash
deploy/install.sh                  # build and install a systemd user service on 127.0.0.1:8484
deploy/install.sh --tailscale      # ... and publish it with `tailscale serve` (HTTPS, tailnet only, RA_AUTH=tailscale)
journalctl --user -u research-assist -f        # logs
```

Then open `https://<host>.<tailnet>.ts.net:8484` on your other devices. On a phone, *Add to Home Screen*
installs it as an app.

**Your home network with an access token**: in `.env` set `RA_AUTH=token`, `RA_HOST=0.0.0.0` and
`RA_PUBLIC_URL=http://<this computer's address or name>:8484` (the server answers only to the names it
knows), start it, and run `uv run --project backend research-assist token` to print the sign-in link. Open
it once on each device. With Docker, put `RA_AUTH=token` and `RA_PUBLIC_URL` in `docker.env` and publish the
port on all interfaces in a `compose.override.yaml`:

```yaml
services:
  research-assist:
    ports: !override
      - "8484:8484"
```

and get the link with `docker compose exec research-assist research-assist token`.

**Back up** the data folder (or the Docker volume) while the server is stopped, or
`sqlite3 data/research-assist.db ".backup backup.db"` while it runs.

## Privacy and costs

Everything stays on your machine except what a feature needs to send:

- **Agent harness**: alphaXiv tool calls, the brief, overviews and answers are agent runs on the Claude
  account the harness is signed in to, which sees your interests, project descriptions, GitHub summaries and
  paper titles and abstracts. They count toward that account's plan usage; a brief typically uses the
  equivalent of $0.30-0.45 of API usage and is capped at $2. Without the harness nothing is sent and the
  brief falls back to your backlog.
- **alphaXiv** receives search keywords derived from the above; **arXiv** and **DBLP** receive metadata
  lookups; **Zotero** and **GitHub** are called with your own credentials. Private repositories are
  summarised only if you allow it in Settings, and any repository can be excluded.
- Semantic search runs locally (the bge-small model); nothing is sent for it.

## How it works

```
browser ─▶ uvicorn :8484 ── FastAPI (backend/) ── SQLite + FTS5 + bge-small embeddings (data/)
                              ├─ agent harness (`claude -p`) ── claude.ai connectors (alphaXiv, Google Drive)
                              ├─ arXiv API, DBLP (metadata, BibTeX)   ├─ GitHub API   └─ Zotero Web API
                              ├─ background jobs + scheduler          └─ MCP server (/mcp)
React web app (frontend/), served by the same process
```

alphaXiv is reached through the agent harness signed in on the server: the app asks a small model to make
exact alphaXiv tool calls and reads the raw tool results from the stream (no extra OAuth, no data retyped by
a model). Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), API: [docs/API.md](docs/API.md),
projects and Zotero: [docs/PROJECTS.md](docs/PROJECTS.md), sources: [docs/SOURCES.md](docs/SOURCES.md),
agents: [docs/MCP.md](docs/MCP.md), theme: [docs/THEME.md](docs/THEME.md).

## Develop

```bash
uv run --project backend pytest backend/tests          # backend tests (no network); -m live for live checks
uv run --project backend research-assist serve --port 8495
cd frontend && npm ci && RA_BACKEND_URL=http://127.0.0.1:8495 npm run dev    # web app with hot reload
uv run --project backend research-assist job alphaxiv_sync   # run any job by hand (`jobs` lists them)
```

In PowerShell, set the variable first: `$env:RA_BACKEND_URL="http://127.0.0.1:8495"; npm run dev`.

CI (`.github/workflows/ci.yml`) runs the backend tests, the web app build and the Docker build.

## Credits

The look is Rosé Pine, as on the author's site, [justin-chae.org](https://justin-chae.org)
([docs/THEME.md](docs/THEME.md)). Sample library: paper metadata from the [arXiv API](https://info.arxiv.org/help/api/index.html)
(CC0); everything else in it is made up.

[MIT](LICENSE)
