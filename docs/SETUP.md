# Setup

Everything about running Research Assist beyond the quick start: the Docker image, running it without
Docker, connecting your accounts, configuration, and what leaves your machine.

## Docker

The [quick start](../README.md#quick-start) runs it with [Docker](https://docs.docker.com/get-docker/):

```bash
git clone https://github.com/HuNtErJ1324/research-assistant
cd research-assistant
docker compose up
```

The first run builds the image (a few minutes, about 1.3 GB); later runs reuse the build cache and start in
seconds. When the log says **Research Assist is ready**, open **http://localhost:8484**. The first start
loads a **sample library**: 31 real arXiv papers, with made-up reading history, notes, highlights, projects
and three daily briefs, so every page has something to show. Nothing is needed to explore it: no account,
API key or sign-in. When you're ready, connect your own accounts ([below](#connect-your-accounts)) and remove
the sample from the banner at the top of each page.

The image has everything: the server and web app, background jobs, the MCP server, pdftotext, git, the
agent harness (Claude Code) and the embedding model for semantic search. Your data lives in the
`research-assist-data` volume, so `docker compose down` and `up` keep it (`down -v` deletes it). To update,
`git pull` and run `docker compose up` again. Every `up` builds the image before it starts, so you always
run the code you pulled: only what changed is rebuilt (the dependencies and the embedding model stay
cached), which takes seconds when nothing did. That build checks Docker Hub for the base images, so it
needs a network connection; offline, `docker compose up --no-build` starts the image you already built.
`PORT=9000 docker compose up` uses another port (PowerShell: `$env:PORT=9000; docker compose up`; or put
`PORT=9000` in a `.env` file next to `compose.yaml`).

## Without Docker

You need [uv](https://docs.astral.sh/uv/getting-started/installation/) and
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

## Configuration

Preferences (timezone, brief time, models, sync interval, two-way sync, semantic search) are in Settings.
Server options are environment variables: in `docker.env` next to `compose.yaml` for Docker, or in `.env` at
the repository root otherwise. The most useful ones:

| Variable | Default | |
|---|---|---|
| `RA_AUTH` | `local` (`none` in Docker) | who may use the server: see [Deploy](DEPLOY.md) |
| `RA_TIMEZONE` | this machine's zone | the day the brief belongs to; until you set one, the web app adopts your browser's |
| `RA_DEMO` | `1` | `0`: don't load the sample library into an empty database |
| `RA_PORT`, `RA_HOST` | `8484`, `127.0.0.1` | where `serve` and `up` listen |
| `RA_DATA_DIR` | `data/` (`/data` in Docker) | database, secrets, model cache |
| `RA_CLAUDE_BIN` | `claude` on PATH | the agent harness binary (Claude Code) |
| `RA_PUBLIC_URL` | | the address other devices use (links in the Atom feed and sign-in links) |
| `RA_GITHUB_CLIENT_ID` | | enables "Sign in with GitHub" |

All of them are listed in [backend/research_assist/config.py](../backend/research_assist/config.py). The sample
library can be removed from its banner, with `research-assist demo clear` (in Docker:
`docker compose exec research-assist research-assist demo clear`), and loaded again from the empty Today
page or with `demo seed`.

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
