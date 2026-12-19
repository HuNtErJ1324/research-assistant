<img src="assets/icon.svg" width="64" height="64" alt="">

# Research Assist

A self-hosted research hub for people who read a lot of papers: your library, full texts, highlights, notes
and drafts in one searchable place, plus a daily reading brief. It runs on your own computer or server.

![The Today page: a daily brief with one paper to read in depth, quick reads and new papers](docs/today.webp)

| | |
|---|---|
| ![Library search: "generating images in fewer steps" finds the diffusion and flow-matching papers by meaning](docs/library.webp) | ![A research project: description, linked repos, papers to cite and a BibTeX export](docs/project.webp) |

- **Library**: every paper from alphaXiv, Zotero and your imports, deduplicated and searchable by keyword or by meaning.
- **Daily brief**: each morning an agent picks what to read next from your interests, projects and backlog.
- **Everything in one place**: full texts, your Zotero and alphaXiv highlights, notes, and Google Docs and LaTeX drafts.
- **Research projects**: per-project citation libraries with BibTeX export, kept in step with Zotero.
- **alphaXiv sync**: mirrors your alphaXiv folders and syncs reading status back, plus discovery and questions answered from a paper's PDF.
- **For coding agents**: an MCP server lets them search your research, read papers and save notes.

## Quick start

You need [Docker](https://docs.docker.com/get-docker/).

```bash
git clone https://github.com/HuNtErJ1324/research-assistant
cd research-assistant
docker compose up
```

When the log says Research Assist is ready, open http://localhost:8484. It starts on a sample library of 31
real arXiv papers with made-up reading history, notes and briefs, and needs no account, API key or sign-in.
Press Ctrl+C to stop it; your data is kept for the next `docker compose up`.

## Learn more

- [Setup](docs/SETUP.md): the Docker image, running without Docker, connecting your accounts, configuration, privacy.
- [Features](docs/FEATURES.md): everything it does, in detail.
- [Deploy](docs/DEPLOY.md): always on, from your other devices, and backups.
- [Coding agents (MCP)](docs/MCP.md): connect an agent and see its tools.
- [Architecture](docs/ARCHITECTURE.md): how it works, module interfaces, and how to develop it.
- [HTTP API](docs/API.md): every endpoint.

## License

[MIT](LICENSE). The look is Rosé Pine, as on the author's site, [justin-chae.org](https://justin-chae.org) ([theme](docs/THEME.md)).
Sample library: paper metadata from the [arXiv API](https://info.arxiv.org/help/api/index.html) (CC0); everything else in it is made up.
