# Features

What Research Assist does, in more detail than the [README](../README.md).

![Library search: "generating images in fewer steps" finds the diffusion and flow-matching papers by meaning](library.webp)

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
- **Everything in one place** ([SOURCES.md](SOURCES.md)): the full text of every paper (arXiv PDF,
  or the PDF stored in Zotero), split into page-numbered passages; your Zotero notes and PDF annotations and
  your alphaXiv highlights, shown on each paper and searchable; **Notes** you or an agent write here; Google
  Drive folders and files and git repositories (Overleaf, GitHub: LaTeX, BibTeX, markdown) that you add as
  sources, mirrored read-only and linked to the library papers they cite. **Search** (`/search`) looks across
  all of it at once.
- **MCP server for coding agents**: `/mcp` gives coding agents tools to search everything above, read
  papers page by page, pull a project's BibTeX and save findings as notes ([MCP.md](MCP.md)).
- **GitHub**: what you're actively working on (recent commits and PRs across your repos, summarised) feeds
  your interests and the brief.

![A research project: description, linked repos, papers to cite and a BibTeX export](project.webp)
