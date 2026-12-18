"""MCP server for coding agents (docs/MCP.md): the library, projects and alphaXiv as tools.

Served over Streamable HTTP at /mcp by the same uvicorn process as the web app (app.py mounts it), so
it sits behind the same checks (auth.AuthMiddleware: Host allowlist, cross-site refusal, then the
RA_AUTH mode: this machine only, the access token as a Bearer header, Tailscale identity, or none) and
shares the database, the job runner and the claude slots. It is
stateless with plain JSON responses: every call is independent, so a restart never strands a client
session.

Tools are thin wrappers over the domain modules. Results are compact dicts (abstracts trimmed in lists)
because their reader is a model with a context budget. Writes record origin "mcp" in the paper history
where the domain function takes an origin, and follow the app's usual side effects: status changes and
additions push to alphaXiv when two-way sync is on, project membership changes notify Zotero.
"""

from __future__ import annotations

import functools
import html
import logging
import re
import time
from collections.abc import Callable
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.routing import BaseRoute

from . import (
    __version__,
    alphaxiv,
    arxiv,
    bibtex,
    brief,
    db,
    documents,
    github,
    importer,
    interests,
    papers,
    passages,
    projects,
    search,
)
from .config import get_config
from .models import (
    AddPaperRequest,
    DocumentCreate,
    DocumentPatch,
    DocumentSummary,
    PaperPatch,
    PaperSummary,
    Passage,
    ProjectCreate,
    ProjectImportRequest,
    ProjectPaperPatch,
)

log = logging.getLogger(__name__)

MCP_PATH = "/mcp"
ORIGIN = "mcp"
LIST_ABSTRACT_CHARS = 400
LIST_AUTHORS = 6
CLAUDE_SLOT_WAIT_S = 60.0      # agents tolerate a longer wait for a free claude run than a browser does
ASK_POLL_S = 1.5
ASK_MAX_WAIT_S = 300
STATUS_VALUES = ("inbox", "to_read", "reading", "done", "archived")
PASSAGE_CHARS = 1500           # a whole chunk (passages.CHUNK_CHARS) plus slack
READ_MAX_CHARS = 60_000        # per read_paper / read_document call; ask for more pages / an offset

INSTRUCTIONS = """\
Research Assist is the user's research hub: their paper library (everything saved on alphaXiv and
Zotero, with reading status, tags, notes, their highlights, AI overviews and the full text of the papers),
research projects linked to GitHub repos with cited papers and BibTeX, and their research documents:
notes (written by them or by agents), Google Docs and LaTeX/Overleaf manuscripts.

- Start with get_research_profile to learn what the user works on (interests, current GitHub work,
  projects, recent reading).
- search_everything looks across papers, passages inside papers/documents, and documents at once.
  search_library (papers), search_passages (exact passages, with page numbers) and list_documents go
  deeper. read_paper reads a paper's full text by page; read_document reads a document.
- Look beyond the library with discover_papers (alphaXiv search).
- Record findings, literature reviews and ideas with save_note (linked to a project and papers) so they
  stay in the user's hub; append to an existing note instead of making near-duplicates.
- A paper is named by an arXiv id (2401.12345), an arXiv/alphaXiv URL, or the id search returns.
- Working in a git repo? get_project accepts "owner/repo" and finds the project linked to it.
- get_bibtex gives citable entries with stable cite keys (published versions from DBLP when known).
- add_paper, add_to_project, update_paper and create_project change the user's real library, and
  additions and status changes also sync to their alphaXiv. Use them when the user asks you to save,
  cite or organise papers, not on your own initiative.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
READ_REMOTE = ToolAnnotations(read_only_hint=True, open_world_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True)


# ------------------------------------------------------------------------------------------------
# Shaping results
# ------------------------------------------------------------------------------------------------
def _trim(text: str | None, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _authors(authors: list[str], limit: int = LIST_AUTHORS) -> str:
    shown = ", ".join(authors[:limit])
    return shown + (" et al." if len(authors) > limit else "")


def _snippet(raw: str | None) -> str | None:
    """FTS snippet as plain text with **bold** matches (search.render_snippet emits escaped HTML + <mark>)."""
    if not raw:
        return None
    return html.unescape(re.sub(r"</?mark>", "**", raw))


def _paper_brief(s: PaperSummary, *, abstract_chars: int = LIST_ABSTRACT_CHARS) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": s.id,
        "title": s.title,
        "authors": _authors(s.authors),
        "published": s.published_date,
        "status": s.status,
    }
    if s.venue:
        out["venue"] = s.venue
    if s.cite_key:
        out["cite_key"] = s.cite_key
    if s.tags:
        out["tags"] = s.tags
    if s.priority:
        out["priority"] = s.priority
    if s.rating:
        out["rating"] = s.rating
    out["url"] = s.url
    if abstract_chars:
        out["abstract"] = _trim(s.abstract, abstract_chars)
    return out


# ------------------------------------------------------------------------------------------------
# Resolving references
# ------------------------------------------------------------------------------------------------
def _paper_id(ref: str) -> str:
    pid = papers.resolve_paper_id((ref or "").strip())
    if pid is None:
        raise ToolError(
            f"no paper {ref!r} in the library. Find it with search_library, or add it with add_paper "
            "(arXiv id, URL or title)."
        )
    return pid


def _paper_id_or_stub(ref: str) -> str:
    """Id of a known paper, or of a new hidden 'inbox' row for an arXiv paper outside the library (so
    alphaXiv's overview / Ask this paper work for discovered papers without adding them to the library)."""
    ref = (ref or "").strip()
    pid = papers.resolve_paper_id(ref)
    if pid is not None:
        return pid
    aid = arxiv.normalize_arxiv_id(ref)
    if aid is None:
        raise ToolError(f"no paper {ref!r} in the library, and it is not an arXiv id or URL")
    try:
        meta = arxiv.fetch_metadata([aid]).get(aid)
    except arxiv.ArxivError as e:
        raise ToolError(f"arXiv is unavailable: {e}") from e
    if meta is None:
        raise ToolError(f"arXiv has no paper {aid}")
    pid, _ = papers.upsert_paper({**papers.fields_from_meta(meta), "source": "discover"}, origin=ORIGIN, status="inbox")
    return pid


def _project_choices() -> str:
    rows = db.conn().execute("SELECT id, name, slug FROM projects ORDER BY (status != 'active'), name").fetchall()
    if not rows:
        return "There are no projects yet (create_project makes one)."
    return "Projects: " + "; ".join(f"{r['name']} (id {r['id']}, slug {r['slug']})" for r in rows)


def _project_id(ref: str | int) -> int:
    """A project by id, slug, name (case-insensitive) or linked GitHub repo ("owner/repo" or URL)."""
    s = str(ref).strip()
    c = db.conn()
    if s.isdigit():
        row = c.execute("SELECT id FROM projects WHERE id = ?", (int(s),)).fetchone()
        if row:
            return int(row["id"])
    row = c.execute(
        "SELECT id FROM projects WHERE slug = ? OR lower(name) = lower(?) ORDER BY id LIMIT 1", (s.lower(), s)
    ).fetchone()
    if row:
        return int(row["id"])
    try:
        full = projects.normalize_repo(s)
    except ValueError:
        full = None
    if full:
        rows = c.execute(
            "SELECT DISTINCT p.id, p.name FROM project_repos pr JOIN projects p ON p.id = pr.project_id "
            "WHERE lower(pr.full_name) = lower(?) ORDER BY (p.status != 'active'), p.id",
            (full,),
        ).fetchall()
        if len(rows) == 1:
            return int(rows[0]["id"])
        if rows:
            names = ", ".join(f"{r['name']} (id {r['id']})" for r in rows)
            raise ToolError(f"{full} is linked to several projects: {names}. Name one by id.")
        raise ToolError(f"no project is linked to the repo {full}. {_project_choices()}")
    raise ToolError(f"no project matches {s!r}. {_project_choices()}")


def _statuses(value: str | None) -> list[str] | None:
    """search_papers' status filter from 'library' (default set), 'all', or a comma list of statuses."""
    v = (value or "library").strip().lower()
    if v == "library":
        return None
    if v == "all":
        return ["all"]
    out = [p.strip() for p in v.split(",") if p.strip()]
    bad = [p for p in out if p not in STATUS_VALUES]
    if bad or not out:
        raise ToolError(f"invalid status {value!r}: use 'library', 'all', or a comma list of {', '.join(STATUS_VALUES)}")
    return out


def _folder_id(ref: str) -> str:
    folders = papers.list_folders()
    for f in folders:
        if ref.strip() == f.folder_id or f.name.lower() == ref.strip().lower():
            return f.folder_id
    raise ToolError(f"no folder {ref!r}. Folders: {', '.join(f.name for f in folders) or 'none'}")


def _app_link(path: str) -> str | None:
    base = get_config().public_url
    return f"{base}{path}" if base else None


def _doc_brief(d: DocumentSummary, *, excerpt: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {"id": d.id, "kind": d.kind, "title": d.title}
    if d.project:
        out["project"] = d.project.name
    if d.source:
        out["source"] = d.source.name
    if d.url:
        out["url"] = d.url
    out["updated"] = d.modified_at or d.updated_at
    if excerpt and d.excerpt:
        out["excerpt"] = d.excerpt
    return out


def _passage_brief(p: Passage, *, chars: int = PASSAGE_CHARS) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if p.paper:
        out.update(paper=p.paper.id, title=p.paper.title)
        if p.page:
            out["page"] = p.page
    elif p.document:
        out.update(document=p.document.id, title=p.document.title, kind=p.document.kind)
    out["text"] = _trim(p.text, chars)
    return out


def _alphaxiv_failure(e: alphaxiv.AlphaxivError) -> ToolError:
    if isinstance(e, alphaxiv.AlphaxivBusy):
        return ToolError(f"{e} Try again in a minute.")
    return ToolError(f"alphaXiv is unavailable: {e}")


# ------------------------------------------------------------------------------------------------
# Server
# ------------------------------------------------------------------------------------------------
def _registrar(mcp: MCPServer) -> Callable[[ToolAnnotations], Callable[[Callable[..., Any]], Callable[..., Any]]]:
    """@tool(annotations) that registers fn and turns the domain modules' LookupError / ValueError into
    ToolError, whose text reaches the agent (the SDK hides the message of any other exception)."""

    def tool(annotations: ToolAnnotations) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def register(fn: Callable[..., Any]) -> Callable[..., Any]:
            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                try:
                    return fn(*args, **kwargs)
                except ToolError:
                    raise
                except (LookupError, ValueError) as e:
                    raise ToolError(str(e) or type(e).__name__) from e

            mcp.add_tool(wrapper, annotations=annotations)
            return fn

        return register

    return tool


def build_server() -> MCPServer:
    """A fresh server (its HTTP session manager can run only once, and tests build one app per test)."""
    mcp = MCPServer(
        name="research-assist",
        title="Research Assist",
        description="The user's paper library, research projects and BibTeX, plus alphaXiv search.",
        instructions=INSTRUCTIONS,
        version=__version__,
    )
    tool = _registrar(mcp)

    # -------------------------------------------------------------------------------- library reads
    @tool(READ_ONLY)
    def search_library(
        query: str = "",
        status: str = "library",
        project: str | int | None = None,
        tag: str | None = None,
        folder: str | None = None,
        mode: Literal["hybrid", "keyword", "semantic"] = "hybrid",
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search the user's paper library: keyword (title, authors, abstract, notes, tags, the user's
        highlights, AI overview) fused with semantic similarity, so a description of an idea finds papers
        that use other words.

        query: words, a "quoted phrase", or a description; empty lists the most recently added papers.
        status: "library" (default: everything but inbox and archived), "all", or a comma list of
            inbox, to_read, reading, done, archived.
        project: only papers in this project (id, slug, name or linked "owner/repo").
        tag: only papers with this tag.
        folder: only papers in this alphaXiv folder (name or id; see get_research_profile).
        limit: 1-50.
        """
        q = query.strip() or None
        result = search.search_papers(
            q,
            status=_statuses(status),
            tag=(tag or "").strip().lower() or None,
            folder=_folder_id(folder) if folder else None,
            project=_project_id(project) if project not in (None, "") else None,
            mode=mode,
            sort="relevance" if q else "added",
            limit=max(1, min(int(limit), 50)),
        )
        items = []
        for hit in result.items:
            item = _paper_brief(hit)
            if (snip := _snippet(hit.snippet)) is not None:
                item["match"] = snip
            items.append(item)
        return {"total": result.total, "results": items}

    @tool(READ_ONLY)
    def get_paper(paper: str) -> dict[str, Any]:
        """Everything the library knows about one paper: full abstract, the user's status, rating, tags
        and notes, projects it belongs to, cite key and venue, answers to earlier questions about it, and
        why past daily briefs recommended it. Accepts an arXiv id or URL, or an id from search.

        Also: the user's highlights and notes from Zotero / alphaXiv, whether the full text is indexed
        (read it with read_paper), and notes/documents about or citing it. The alphaXiv AI overview is
        not included; read it with get_paper_overview.
        """
        pid = _paper_id(paper)
        d = papers.get_detail(pid)
        if d is None:
            raise ToolError(f"no paper {paper!r} in the library")
        out: dict[str, Any] = {
            "id": d.id,
            "arxiv_id": d.arxiv_id,
            "title": d.title,
            "authors": d.authors,
            "published": d.published_date,
            "venue": d.venue,
            "doi": d.doi,
            "categories": d.categories,
            "url": d.url,
            "pdf_url": d.pdf_url,
            "abstract": d.abstract,
            "status": d.status,
            "priority": d.priority,
            "rating": d.rating,
            "tags": d.tags,
            "notes": d.notes,
            "cite_key": d.cite_key,
            "started_at": d.started_at,
            "finished_at": d.finished_at,
            "added_at": d.added_at,
            "projects": [{"id": p.id, "name": p.name, "role": p.role} for p in d.projects],
            "overview_cached": bool(d.overview),
        }
        if d.orgs:
            out["orgs"] = d.orgs
        if d.annotations:
            out["highlights_and_notes"] = [
                {k: v for k, v in {"source": a.source, "kind": a.kind, "where": a.location, "text": a.text,
                                   "comment": a.comment, "color": a.color}.items() if v}
                for a in d.annotations
            ]
        out["full_text"] = (
            {"status": d.full_text.status, "pages": d.full_text.pages, **({"error": d.full_text.error} if d.full_text.error else {})}
            if d.full_text else {"status": "not fetched yet (read_paper fetches it)"}
        )
        if d.documents:
            out["documents"] = [{"id": r.id, "kind": r.kind, "title": r.title, "relation": r.relation}
                                for r in d.documents]
        answered = [
            {"question": q.question, "answer": q.answer_md} for q in d.qa if q.status == "ready" and q.answer_md
        ]
        if answered:
            out["questions_answered"] = answered
        pending = [q.question for q in d.qa if q.status == "running"]
        if pending:
            out["questions_pending"] = pending
        if d.brief_mentions:
            out["brief_mentions"] = [
                {"date": m.brief_date, "reason": m.reason, **({"feedback": m.feedback} if m.feedback else {})}
                for m in d.brief_mentions[:5]
            ]
        return out

    @tool(READ_ONLY)
    def list_projects(status: Literal["active", "paused", "archived"] | None = None) -> dict[str, Any]:
        """The user's research projects: id, name, slug, description, linked GitHub repos and paper counts.
        Active projects come first."""
        summaries = projects.list_projects(status)
        repos: dict[int, list[str]] = {}
        for r in db.conn().execute("SELECT project_id, full_name FROM project_repos ORDER BY added_at, rowid"):
            repos.setdefault(int(r["project_id"]), []).append(r["full_name"])
        return {"projects": [
            {
                "id": p.id, "name": p.name, "slug": p.slug, "status": p.status, "description": p.description,
                "repos": repos.get(p.id, []), "papers": p.paper_count, "cited": p.cite_count,
            }
            for p in summaries
        ]}

    @tool(READ_ONLY)
    def get_project(project: str | int, include_abstracts: bool = False) -> dict[str, Any]:
        """One research project: description, linked repos (with summaries of recent work when GitHub is
        connected), and its papers grouped by role, "cite" (the bibliography) and "related" (background),
        with cite keys and the user's per-paper notes.

        project: id, slug, name, or a linked GitHub repo ("owner/repo" or URL), so from inside a repo
            you can pass its remote.
        """
        p = projects.get_project(_project_id(project))

        def entry(pp: Any) -> dict[str, Any]:
            item = _paper_brief(pp.paper, abstract_chars=LIST_ABSTRACT_CHARS if include_abstracts else 0)
            if pp.cite_key:
                item["cite_key"] = pp.cite_key
            if pp.note:
                item["note"] = pp.note
            return item

        return {
            "id": p.id,
            "name": p.name,
            "slug": p.slug,
            "status": p.status,
            "description": p.description,
            "repos": [
                {k: v for k, v in {"repo": r.full_name, "url": r.html_url, "description": r.description,
                                   "summary": r.summary}.items() if v}
                for r in p.repos
            ],
            "cite": [entry(pp) for pp in p.papers if pp.role == "cite"],
            "related": [entry(pp) for pp in p.papers if pp.role == "related"],
        }

    @tool(READ_ONLY)
    def suggest_for_project(project: str | int, limit: int = 10) -> dict[str, Any]:
        """Papers already in the library that are most similar to a project's papers and description but
        not yet part of it: candidates to cite or read. project: id, slug, name or linked "owner/repo"."""
        hits = projects.suggestions(_project_id(project), limit=max(1, min(int(limit), 30)))
        return {"suggestions": [{**_paper_brief(h), "similarity": h.score} for h in hits]}

    @tool(READ_ONLY)
    def get_bibtex(
        paper_ids: list[str] | None = None,
        project: str | int | None = None,
        role: Literal["cite", "related"] | None = None,
    ) -> str:
        """BibTeX entries with the library's stable cite keys (published versions from DBLP when they
        exist, else arXiv). Give paper_ids (ids / arXiv ids) or a project (all its papers, or one role).
        Entries the library has not resolved yet are generated from metadata and refined later."""
        if project not in (None, ""):
            _, text = projects.export_bibtex(_project_id(project), role)
            return text
        if not paper_ids:
            raise ToolError("give paper_ids or a project")
        ids = [_paper_id(p) for p in paper_ids]
        return bibtex.export_bib(ids, f"Exported by Research Assist {db.today_local().isoformat()}")

    @tool(READ_ONLY)
    def get_reading_brief(date: str | None = None) -> dict[str, Any]:
        """The user's daily reading brief: the papers picked for them (one to read deeply, quick reads,
        new papers) with the reason for each. date: YYYY-MM-DD, default today."""
        try:
            day = brief.parse_date(date).isoformat()
        except (ValueError, brief.BriefError) as e:
            raise ToolError(str(e)) from e
        b = brief.get_brief(day)
        if b is None:
            recent = [s.date for s in brief.list_briefs(5) if s.status == "ready"]
            raise ToolError(f"no brief for {day}" + (f"; recent briefs: {', '.join(recent)}" if recent else ""))
        return {
            "date": b.date,
            "status": b.status,
            "headline": b.headline,
            "intro": b.intro_md,
            "items": [
                {
                    "section": it.section,
                    **_paper_brief(it.paper, abstract_chars=0),
                    "reason": it.reason,
                    **({"takeaways": it.takeaways} if it.takeaways else {}),
                    **({"feedback": it.feedback} if it.feedback else {}),
                }
                for it in b.items
            ],
        }

    # -------------------------------------------------------------------------------- alphaXiv reads
    @tool(READ_REMOTE)
    def discover_papers(
        query: str,
        keywords: list[str] | None = None,
        prioritize: Literal["default", "recency", "historical", "popular"] = "default",
    ) -> dict[str, Any]:
        """Search all of arXiv through alphaXiv for papers beyond the library (10-40 s; cached 6 h).
        Each result says whether it is already in the library. Save one with add_paper.

        query: a research question or topic. keywords: optional search terms (default: the query's
        salient words). prioritize: recency for the latest work, historical for foundational papers,
        popular for widely read ones.
        """
        q = query.strip()
        if len(q) < 2:
            raise ToolError("query is too short")
        try:
            results, cached = alphaxiv.discover_cached(q, keywords or [], prioritize, slot_wait_s=CLAUDE_SLOT_WAIT_S)
        except alphaxiv.AlphaxivError as e:
            raise _alphaxiv_failure(e) from e
        items = []
        for r in results:
            item: dict[str, Any] = {
                "id": r.arxiv_id or r.paper_id,
                "title": r.title,
                "authors": _authors(r.authors),
                "published": r.published_date,
                "url": r.url,
                "abstract": _trim(r.snippet, LIST_ABSTRACT_CHARS),
                "in_library": r.in_library,
            }
            if r.orgs:
                item["orgs"] = r.orgs[:4]
            if r.in_library:
                item["status"] = r.status
            items.append(item)
        return {"cached": cached, "results": items}

    @tool(READ_REMOTE)
    def get_paper_overview(paper: str, refresh: bool = False) -> str:
        """alphaXiv's AI report on a paper (markdown: problem, method, results, limitations), usually a few
        thousand words. Cached after the first read (fetching takes 10-60 s). Works for any arXiv paper,
        in the library or not."""
        pid = _paper_id_or_stub(paper)
        try:
            ov = alphaxiv.get_overview(pid, refresh=refresh, slot_wait_s=CLAUDE_SLOT_WAIT_S)
        except LookupError as e:
            raise ToolError(str(e)) from e
        except alphaxiv.AlphaxivError as e:
            raise _alphaxiv_failure(e) from e
        return ov.markdown

    @tool(ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
    def ask_paper(paper: str, question: str, wait_seconds: int = 50) -> dict[str, Any]:
        """Ask a question about one paper; a Claude agent answers it from the paper's PDF via alphaXiv
        (typically 30-120 s). Works for any arXiv paper. The answer is also kept on the paper's page.

        wait_seconds: how long to wait for the answer (5-300). If it is not ready by then the result
        says so; the answer later appears under questions_answered in get_paper.
        """
        q = question.strip()
        if len(q) < 3:
            raise ToolError("question is too short")
        try:
            alphaxiv.require_claude()   # before _paper_id_or_stub adds an unknown paper
        except alphaxiv.AlphaxivError as e:
            raise _alphaxiv_failure(e) from e
        pid = _paper_id_or_stub(paper)
        alphaxiv.fail_stale_questions()
        try:
            qa = alphaxiv.ask_paper(pid, q[:2000])
        except LookupError as e:
            raise ToolError(str(e)) from e
        except alphaxiv.AlphaxivError as e:
            raise _alphaxiv_failure(e) from e
        deadline = time.monotonic() + max(5, min(int(wait_seconds), ASK_MAX_WAIT_S))
        row = alphaxiv.get_qa(qa.id) or {}
        while row.get("status") == "running" and time.monotonic() < deadline:
            time.sleep(ASK_POLL_S)
            row = alphaxiv.get_qa(qa.id) or {}
        status = row.get("status", "failed")
        if status == "ready":
            return {"status": "ready", "paper": pid, "answer": row.get("answer_md")}
        if status == "running":
            return {"status": "running", "paper": pid,
                    "note": "still answering; call get_paper later and look under questions_answered"}
        return {"status": "failed", "paper": pid, "error": row.get("error") or "the question failed"}

    # -------------------------------------------------------------------------------- writes
    @tool(WRITE)
    def add_paper(
        ref: str,
        status: Literal["to_read", "reading", "done"] = "to_read",
        tags: list[str] | None = None,
        project: str | int | None = None,
        role: Literal["cite", "related"] = "related",
        note: str | None = None,
    ) -> dict[str, Any]:
        """Save a paper to the user's library (and to their alphaXiv when two-way sync is on).

        ref: arXiv id, arXiv/alphaXiv URL, arXiv DOI, or an exact-ish title.
        status: reading status for a new paper (an existing paper keeps its own unless it was only a
            suggestion).
        project / role / note: also attach it to a project as "cite" or "related", with a note on why.
        """
        try:
            detail, created = importer.add_paper(
                AddPaperRequest(ref=ref, status=status, tags=tags or [], push_to_alphaxiv=True), origin=ORIGIN
            )
        except importer.RefError as e:
            raise ToolError(str(e)) from e
        out: dict[str, Any] = {"created": created, "paper": _paper_brief(detail)}
        if project not in (None, ""):
            out["project"] = _attach([detail.id], project, role, note)
        return out

    def _attach(ids: list[str], project: str | int, role: str, note: str | None) -> dict[str, Any]:
        project_id = _project_id(project)
        projects.add_papers(project_id, ids, role)
        if note and note.strip():
            for pid in ids:
                projects.update_project_paper(project_id, pid, ProjectPaperPatch(note=note.strip()))
        p = projects.get_project(project_id)
        keys = {pp.paper.id: pp.cite_key for pp in p.papers}
        return {"id": p.id, "name": p.name, "role": role, "cite_keys": {pid: keys.get(pid) for pid in ids}}

    @tool(WRITE)
    def add_to_project(
        project: str | int,
        refs: list[str],
        role: Literal["cite", "related"] = "cite",
        note: str | None = None,
    ) -> dict[str, Any]:
        """Attach papers to a research project, as "cite" (in its bibliography) or "related". Papers not
        yet in the library are added first (status to_read, not pushed to alphaXiv). A paper already in
        the project moves to the given role. Returns the cite keys to use in \\cite{}.

        refs: arXiv ids, URLs, titles, or a BibTeX entry, one per item.
        note: why the paper matters to the project (shown next to it).
        """
        project_id = _project_id(project)
        refs = [r.strip() for r in refs if r and r.strip()]
        if not refs:
            raise ToolError("refs is empty")
        known: list[str] = []
        rest: list[str] = []
        for r in refs:
            pid = papers.resolve_paper_id(r)
            (known.append(pid) if pid is not None else rest.append(r))
        unresolved: list[dict[str, str]] = []
        added: list[str] = []
        if rest:
            result = projects.import_into_project(
                project_id,
                ProjectImportRequest(text="\n".join(rest), role=role, status="to_read", push_to_alphaxiv=False),
            )
            added = [p.id for p in result.added]
            known += [p.id for p in result.existing]
            unresolved = [{"ref": u.line, "reason": u.reason} for u in result.unresolved]
        ids = list(dict.fromkeys(known + added))
        out = _attach(ids, project_id, role, note) if ids else {"id": project_id, "cite_keys": {}}
        out["new_to_library"] = added
        if unresolved:
            out["unresolved"] = unresolved
        return out

    @tool(WRITE)
    def update_paper(
        paper: str,
        status: Literal["inbox", "to_read", "reading", "done", "archived"] | None = None,
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
        priority: int | None = None,
        append_note: str | None = None,
    ) -> dict[str, Any]:
        """Change a paper in the user's library. A status change also moves it between the user's
        alphaXiv folders when two-way sync is on.

        priority: 0 (none) to 3 (high). append_note: text added to the end of the paper's notes (the
        user's existing notes are kept).
        """
        pid = _paper_id(paper)
        row = papers.get_paper(pid)
        assert row is not None
        fields: dict[str, Any] = {}
        if status is not None:
            fields["status"] = status
        if priority is not None:
            if not 0 <= priority <= 3:
                raise ToolError("priority must be 0-3")
            fields["priority"] = priority
        if add_tags or remove_tags:
            drop = set(papers.normalize_tags(remove_tags or []))
            fields["tags"] = [t for t in papers.normalize_tags([*row["tags"], *(add_tags or [])]) if t not in drop]
        if append_note and append_note.strip():
            existing = (row["notes"] or "").rstrip()
            fields["notes"] = (existing + "\n\n" if existing else "") + append_note.strip()
        if not fields:
            raise ToolError("nothing to change: give status, add_tags, remove_tags, priority or append_note")
        detail = papers.update_paper(pid, PaperPatch(**fields), origin=ORIGIN)
        return {"paper": _paper_brief(detail, abstract_chars=0), "notes": detail.notes}

    @tool(ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
    def create_project(name: str, description: str = "", repos: list[str] | None = None) -> dict[str, Any]:
        """Create a research project, optionally linked to GitHub repos ("owner/repo" or URLs). The
        description steers the user's daily brief and project suggestions, so say what it is about."""
        try:
            p = projects.create_project(ProjectCreate(name=name, description=description, repos=repos or []))
        except ValueError as e:
            raise ToolError(str(e)) from e
        return {"id": p.id, "name": p.name, "slug": p.slug, "repos": [r.full_name for r in p.repos]}

    # -------------------------------------------------------------------------------- the whole hub
    @tool(READ_ONLY)
    def get_research_profile() -> dict[str, Any]:
        """Who the user is as a researcher, from their own data: research interests (with weights),
        what they're building right now on GitHub, their projects, library size by status, what they've
        been reading lately, recent notes, alphaXiv folders and top tags, and the synced document
        sources. Call this first to ground any research task in the user's context."""
        c = db.conn()
        counts = {r["status"]: r["n"] for r in c.execute("SELECT status, count(*) AS n FROM papers GROUP BY status")}
        recent_done = c.execute(
            "SELECT id FROM papers WHERE status = 'done' ORDER BY coalesce(finished_at, status_changed_at) DESC LIMIT 10"
        ).fetchall()
        reading = c.execute("SELECT id FROM papers WHERE status = 'reading' ORDER BY status_changed_at DESC LIMIT 10").fetchall()
        summaries = papers.get_summaries([r["id"] for r in [*recent_done, *reading]])

        def titles(rows: list[Any]) -> list[dict[str, str]]:
            return [{"id": r["id"], "title": summaries[r["id"]].title} for r in rows if r["id"] in summaries]

        repos = github.active_projects(True)[:12]
        text_counts = {r["status"]: r["n"] for r in c.execute("SELECT status, count(*) AS n FROM paper_texts GROUP BY status")}
        return {
            "interests": [
                {k: v for k, v in {"label": i.label, "description": i.description, "keywords": i.keywords,
                                   "weight": i.weight}.items() if v not in ("", [], None)}
                for i in interests.list_interests(active_only=True)
            ],
            "current_work": {
                "summary": github.focus_summary(),
                "repos": [{k: v for k, v in {"repo": r.get("full_name"), "summary": r.get("summary") or r.get("description"),
                                             "last_activity": r.get("last_activity_at")}.items() if v} for r in repos],
            },
            "projects": [
                {"id": p.id, "name": p.name, "status": p.status, "description": _trim(p.description, 400),
                 "papers": p.paper_count, "cited": p.cite_count}
                for p in projects.list_projects()
            ],
            "library": {
                "by_status": counts,
                "full_text_indexed": text_counts.get("ready", 0),
                "annotated_papers": c.execute("SELECT count(DISTINCT paper_id) FROM paper_annotations").fetchone()[0],
            },
            "reading_now": titles(reading),
            "recently_finished": titles(recent_done),
            "recent_notes": [_doc_brief(d, excerpt=False) for d in documents.list_documents(kind="note", limit=8).items],
            "folders": [{"name": f.name, "papers": f.paper_count} for f in papers.list_folders()],
            "top_tags": [{"tag": t.tag, "papers": t.count} for t in papers.list_tags()[:20]],
            "document_sources": [
                {"name": r["name"], "kind": r["kind"], "documents": r["n"]}
                for r in c.execute("SELECT s.name, s.kind, (SELECT count(*) FROM documents d WHERE d.source_id = s.id) AS n "
                                   "FROM doc_sources s WHERE s.enabled = 1 ORDER BY s.name")
            ],
        }

    @tool(READ_ONLY)
    def search_everything(query: str, limit: int = 6) -> dict[str, Any]:
        """One search across the whole research hub: papers (metadata, notes, highlights), passages
        inside paper full texts and documents (with page numbers), and documents (notes, Google Docs,
        LaTeX). Use it first for any topic; go deeper with search_library / search_passages /
        list_documents. limit: per group, 1-15."""
        q = query.strip()
        if not q:
            raise ToolError("query is empty")
        res = documents.search_all(q, max(1, min(int(limit), 15)))
        return {
            "papers": [_paper_brief(h, abstract_chars=200) for h in res.papers],
            "passages": [_passage_brief(p, chars=700) for p in res.passages],
            "documents": [_doc_brief(d) for d in res.documents],
        }

    @tool(READ_ONLY)
    def search_passages(
        query: str,
        paper: str | None = None,
        project: str | int | None = None,
        kind: Literal["paper", "document"] | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Find passages (≈1,400-character chunks) inside the full text of the user's papers and inside
        their documents, by keyword + meaning. Each paper passage has its PDF page, so you can quote and
        cite it or read around it with read_paper.

        paper: only this paper. project: only papers and documents of this project.
        kind: "paper" (full texts only) or "document" (notes, Docs, LaTeX only). limit: 1-30.
        """
        q = query.strip()
        if not q:
            raise ToolError("query is empty")
        result = passages.search_passages(
            q,
            paper_id=_paper_id(paper) if paper else None,
            project_id=_project_id(project) if project not in (None, "") else None,
            kind=kind,
            limit=max(1, min(int(limit), 30)),
        )
        return {"total": result.total, "passages": [_passage_brief(p) for p in result.items]}

    @tool(READ_REMOTE)
    def read_paper(paper: str, pages: str | None = None) -> dict[str, Any]:
        """Read a paper's full text (extracted from its PDF), page by page. pages: "5", "3-7" or "12-"
        (default: from the start, up to ~60,000 characters; the result says which pages remain). The
        first read of a paper without an indexed text fetches it (arXiv or the user's Zotero PDF, ~5-30 s);
        works for any arXiv paper, in the library or not."""
        from . import fulltext

        pid = _paper_id_or_stub(paper)
        info = fulltext.text_info(pid)
        if info is None or info.status != "ready":
            info = fulltext.fetch_one(pid, force=info is not None and info.status == "failed")
        if info.status != "ready":
            raise ToolError(f"no full text for {pid}: {info.error or info.status}. Try get_paper_overview instead.")
        try:
            result = fulltext.pages(pid, pages)
        except ValueError as e:
            raise ToolError(f"invalid pages {pages!r}: {e}") from e
        out_pages: list[dict[str, Any]] = []
        used = 0
        for pg in result.pages:
            if out_pages and used + len(pg.text) > READ_MAX_CHARS:
                break
            out_pages.append({"page": pg.page, "text": pg.text})
            used += len(pg.text)
        out: dict[str, Any] = {"paper": pid, "total_pages": result.total_pages, "pages": out_pages}
        if out_pages and len(out_pages) < len(result.pages):
            nxt = result.pages[len(out_pages)].page
            out["more"] = f"stopped at ~{READ_MAX_CHARS} characters; continue with pages=\"{nxt}-\""
        return out

    @tool(READ_ONLY)
    def list_documents(
        query: str | None = None,
        kind: Literal["note", "gdoc", "latex", "file", "zotero_note"] | None = None,
        project: str | int | None = None,
        paper: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """The user's research documents: notes (written in the app or by agents), Google Docs/Drive files,
        LaTeX/BibTeX/markdown files from git (Overleaf, GitHub) and standalone Zotero notes. Newest first,
        or by relevance with a query. project / paper: only documents of that project / about or citing
        that paper. Read one with read_document."""
        result = documents.list_documents(
            query.strip() if query and query.strip() else None,
            kind=kind,
            project_id=_project_id(project) if project not in (None, "") else None,
            paper_id=_paper_id(paper) if paper else None,
            limit=max(1, min(int(limit), 100)),
        )
        return {"total": result.total, "documents": [_doc_brief(d) for d in result.items]}

    @tool(READ_ONLY)
    def read_document(document_id: int, offset: int = 0) -> dict[str, Any]:
        """A document's full body (markdown, LaTeX, BibTeX or text) with its project, linked papers and
        link to the original. Long bodies come in ~60,000-character parts: pass offset to continue."""
        d = documents.require(int(document_id))
        start = max(0, int(offset))
        body = d.body[start:start + READ_MAX_CHARS]
        out: dict[str, Any] = {
            **_doc_brief(d, excerpt=False),
            "format": d.format,
            "editable": d.editable,
            "papers": [{"id": p.paper.id, "title": p.paper.title, "relation": p.relation} for p in d.papers],
            "body": body,
        }
        if (link := _app_link(f"/notes/{d.id}")) is not None:
            out["app_url"] = link
        if start + len(body) < len(d.body):
            out["more"] = f"body continues; call again with offset={start + len(body)} (total {len(d.body)} chars)"
        return out

    @tool(WRITE)
    def save_note(
        body: str,
        title: str = "",
        project: str | int | None = None,
        paper_ids: list[str] | None = None,
        document_id: int | None = None,
        append: bool = False,
    ) -> dict[str, Any]:
        """Save research writing to the user's hub as a markdown note: findings, a literature review,
        an experiment log, ideas. It becomes searchable, shows in the app's Notes, and on the pages of
        its project and papers.

        To update a note pass document_id: append=true adds body to the end (keeps what is there),
        otherwise body replaces it (title optional then). project: id, slug, name or "owner/repo".
        paper_ids: papers the note is about (arXiv ids / library ids; must be in the library — add_paper
        first).
        """
        project_id = _project_id(project) if project not in (None, "") else None
        if document_id is not None:
            if append:
                doc = documents.append_to_note(int(document_id), body, origin=ORIGIN)
            else:
                patch = DocumentPatch(title=title or None, body=body)
                doc = documents.update_note(int(document_id), patch, origin=ORIGIN)
            if project_id is not None or paper_ids:
                fields: dict[str, Any] = {}
                if project_id is not None:
                    fields["project_id"] = project_id
                if paper_ids:
                    fields["paper_ids"] = sorted({p.paper.id for p in doc.papers} | {_paper_id(x) for x in paper_ids})
                doc = documents.update_note(doc.id, DocumentPatch(**fields), origin=ORIGIN)
            created = False
        else:
            if not title.strip():
                raise ToolError("a new note needs a title")
            doc = documents.create_note(
                DocumentCreate(title=title, body=body, project_id=project_id,
                               paper_ids=[_paper_id(x) for x in (paper_ids or [])]),
                origin=ORIGIN,
            )
            created = True
        out: dict[str, Any] = {"created": created, "document_id": doc.id, "title": doc.title,
                               "chars": doc.chars, "papers": [p.paper.id for p in doc.papers]}
        if doc.project:
            out["project"] = doc.project.name
        if (link := _app_link(f"/notes/{doc.id}")) is not None:
            out["app_url"] = link
        return out

    return mcp


def http_routes(mcp: MCPServer) -> list[BaseRoute]:
    """The Streamable HTTP endpoint (at MCP_PATH) to add to the FastAPI app; the caller must run
    mcp.session_manager.run() in its lifespan. DNS-rebinding protection is the auth middleware's Host
    check (which also knows the tailnet name), so the SDK's own localhost-only check is off."""
    sub = mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return list(sub.routes)
