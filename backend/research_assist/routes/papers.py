"""Papers endpoints (docs/API.md "Papers"): search/list, add, bulk edit, import, tags, folders, CRUD.

Route order matters: /papers/bulk is declared before the generic /papers/{paper_id:path} routes, and
app.py includes this router last so other modules' /papers/{id}/<suffix> routes win.
"""

from __future__ import annotations

from typing import get_args

from fastapi import APIRouter, HTTPException, Query, Response

from .. import db, importer, papers, search
from ..models import (
    AddPaperRequest,
    BulkPatch,
    BulkResult,
    FolderInfo,
    ImportRequest,
    ImportResult,
    PaperDetail,
    PaperList,
    PaperPatch,
    PaperStatus,
    SearchMode,
    TagCount,
)

router = APIRouter(prefix="/api", tags=["papers"])

_STATUSES = set(get_args(PaperStatus))


def _parse_status(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    out: list[str] = []
    for v in values:
        for part in v.split(","):
            s = part.strip().lower()
            if not s:
                continue
            if s != "all" and s not in _STATUSES:
                raise HTTPException(422, f"invalid status {s!r}; expected one of {sorted(_STATUSES)} or 'all'")
            out.append(s)
    return out or None


def _resolve(paper_id: str) -> str:
    pid = papers.resolve_paper_id(paper_id)
    if pid is None:
        raise HTTPException(404, f"paper not found: {paper_id}")
    return pid


@router.get("/papers", response_model=PaperList)
def list_papers(
    q: str | None = None,
    status: list[str] | None = Query(default=None),
    folder: str | None = None,
    tag: str | None = None,
    source: str | None = None,
    project: int | None = None,
    mode: SearchMode = "hybrid",
    sort: str | None = None,
    order: str | None = Query(default=None, pattern="^(asc|desc)$"),
    limit: int = 50,
    offset: int = Query(default=0, ge=0),
) -> PaperList:
    if sort is not None and sort not in search.SORTS:
        raise HTTPException(422, f"invalid sort {sort!r}; expected one of {list(search.SORTS)}")
    if project is not None and db.conn().execute("SELECT 1 FROM projects WHERE id = ?", (project,)).fetchone() is None:
        raise HTTPException(404, f"project not found: {project}")
    q = (q or "").strip() or None
    return search.search_papers(
        q,
        status=_parse_status(status),
        folder=folder or None,
        tag=tag or None,
        source=source or None,
        project=project,
        mode=mode,
        sort=sort or ("relevance" if q else "added"),
        order=order,
        limit=max(1, min(limit, 200)),
        offset=offset,
    )


@router.post("/papers", response_model=PaperDetail, status_code=201)
def add_paper(req: AddPaperRequest, response: Response) -> PaperDetail:
    try:
        detail, created = importer.add_paper(req)
    except importer.RefError as e:
        raise HTTPException(e.status_code, str(e)) from e
    if not created:
        response.status_code = 200
    return detail


@router.post("/papers/bulk", response_model=BulkResult)
def bulk_update(req: BulkPatch) -> BulkResult:
    try:
        return BulkResult(updated=papers.bulk_update(req))
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.post("/import", response_model=ImportResult)
def import_references(req: ImportRequest) -> ImportResult:
    return importer.import_references(req)


@router.get("/tags", response_model=list[TagCount])
def list_tags() -> list[TagCount]:
    return papers.list_tags()


@router.get("/folders", response_model=list[FolderInfo])
def list_folders() -> list[FolderInfo]:
    return papers.list_folders()


@router.get("/papers/{paper_id:path}", response_model=PaperDetail)
def get_paper(paper_id: str) -> PaperDetail:
    detail = papers.get_detail(_resolve(paper_id))
    if detail is None:
        raise HTTPException(404, f"paper not found: {paper_id}")
    return detail


@router.patch("/papers/{paper_id:path}", response_model=PaperDetail)
def patch_paper(paper_id: str, patch: PaperPatch) -> PaperDetail:
    try:
        return papers.update_paper(_resolve(paper_id), patch)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.delete("/papers/{paper_id:path}", status_code=204)
def delete_paper(paper_id: str) -> Response:
    if not papers.delete_paper(_resolve(paper_id)):
        raise HTTPException(404, f"paper not found: {paper_id}")
    return Response(status_code=204)
