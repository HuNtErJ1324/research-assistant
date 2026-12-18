"""Full-text endpoints (docs/SOURCES.md "HTTP API"): a paper's text by page, fetch-now, indexing status.

The /papers/{id}/text* routes must be registered before the generic /papers/{paper_id:path} routes
(app.py includes this router ahead of routes/papers.py). Errors: 404 for an unknown paper or a paper
without indexed text, 422 for a bad page range.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import fulltext, papers
from ..models import FullTextStatus, PaperTextInfo, PaperTextPages

router = APIRouter(prefix="/api", tags=["fulltext"])


def _resolve(paper_id: str) -> str:
    pid = papers.resolve_paper_id(paper_id)
    if pid is None:
        raise HTTPException(404, f"paper not found: {paper_id}")
    return pid


@router.get("/papers/{paper_id:path}/text", response_model=PaperTextPages)
def get_text(paper_id: str, pages: str | None = None) -> PaperTextPages:
    pid = _resolve(paper_id)
    try:
        return fulltext.pages(pid, pages)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.post("/papers/{paper_id:path}/text/fetch", response_model=PaperTextInfo)
def fetch_text(paper_id: str, force: bool = False) -> PaperTextInfo:
    pid = _resolve(paper_id)
    try:
        return fulltext.fetch_one(pid, force=force)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


@router.get("/fulltext", response_model=FullTextStatus)
def get_status() -> FullTextStatus:
    return fulltext.status()
