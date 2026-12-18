"""Documents, passages and search-everything endpoints (docs/SOURCES.md "HTTP API")."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response

from .. import db, documents, papers, passages
from ..models import (
    Document,
    DocumentCreate,
    DocumentKind,
    DocumentList,
    DocumentPatch,
    PassageList,
    SearchAll,
)

router = APIRouter(prefix="/api", tags=["documents"])


def _project(project: int | None) -> int | None:
    if project is not None and db.conn().execute("SELECT 1 FROM projects WHERE id = ?", (project,)).fetchone() is None:
        raise HTTPException(404, f"project not found: {project}")
    return project


@router.get("/search", response_model=SearchAll)
def search_all(q: str = "", limit: int = Query(default=8, ge=1, le=20)) -> SearchAll:
    return documents.search_all(q, limit)


@router.get("/passages", response_model=PassageList)
def search_passages(
    q: str = "",
    paper: str | None = None,
    document: int | None = None,
    project: int | None = None,
    kind: Literal["paper", "document"] | None = None,
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
) -> PassageList:
    paper_id = None
    if paper:
        paper_id = papers.resolve_paper_id(paper)
        if paper_id is None:
            raise HTTPException(404, f"paper not found: {paper}")
    return passages.search_passages(q, paper_id=paper_id, document_id=document, project_id=_project(project),
                                    kind=kind, limit=limit, offset=offset)


@router.get("/documents", response_model=DocumentList)
def list_documents(
    q: str | None = None,
    kind: DocumentKind | None = None,
    project: int | None = None,
    source: int | None = None,
    paper: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> DocumentList:
    paper_id = papers.resolve_paper_id(paper) if paper else None
    if paper and paper_id is None:
        raise HTTPException(404, f"paper not found: {paper}")
    return documents.list_documents(q, kind=kind, project_id=_project(project), source_id=source, paper_id=paper_id,
                                    limit=limit, offset=offset)


@router.post("/documents", response_model=Document, status_code=201)
def create_note(req: DocumentCreate) -> Document:
    try:
        return documents.create_note(req)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.get("/documents/{doc_id}", response_model=Document)
def get_document(doc_id: int) -> Document:
    doc = documents.get_document(doc_id)
    if doc is None:
        raise HTTPException(404, f"document not found: {doc_id}")
    return doc


@router.patch("/documents/{doc_id}", response_model=Document)
def patch_note(doc_id: int, patch: DocumentPatch) -> Document:
    try:
        return documents.update_note(doc_id, patch)
    except documents.DocumentReadOnly as e:
        raise HTTPException(409, str(e)) from e
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.delete("/documents/{doc_id}", status_code=204)
def delete_note(doc_id: int) -> Response:
    try:
        documents.delete_note(doc_id)
    except documents.DocumentReadOnly as e:
        raise HTTPException(409, str(e)) from e
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    return Response(status_code=204)
