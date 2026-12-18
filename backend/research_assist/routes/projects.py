"""Projects & BibTeX endpoints (docs/PROJECTS.md "API additions").

Also serves /api/papers/{id}/bibtex*: app.py registers this router before the generic
/api/papers/{paper_id:path} routes, so these more specific paths win. The Zotero endpoints
(/api/zotero*, /api/projects/{id}/zotero) live in routes/zotero.py.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response

from .. import bibtex, papers, projects
from ..models import (
    ImportResult,
    PaperBibtex,
    PaperBibtexUpdate,
    Project,
    ProjectCreate,
    ProjectImportRequest,
    ProjectPaper,
    ProjectPaperPatch,
    ProjectPapersAdd,
    ProjectPatch,
    ProjectRepoAdd,
    ProjectStatus,
    ProjectSummary,
    SearchHit,
)

router = APIRouter(prefix="/api", tags=["projects"])

BIBTEX_MEDIA_TYPE = "text/x-bibtex; charset=utf-8"


# ------------------------------------------------------------------------------------------------
# Projects
# ------------------------------------------------------------------------------------------------
@router.get("/projects", response_model=list[ProjectSummary])
def list_projects(status: ProjectStatus | None = None) -> list[ProjectSummary]:
    return projects.list_projects(status)


@router.post("/projects", response_model=Project, status_code=201)
def create_project(req: ProjectCreate) -> Project:
    try:
        return projects.create_project(req)
    except ValueError as e:      # includes RepoNotFound
        raise HTTPException(422, str(e)) from e


@router.get("/projects/{project_id}", response_model=Project)
def get_project(project_id: int) -> Project:
    try:
        return projects.get_project(project_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


@router.patch("/projects/{project_id}", response_model=Project)
def patch_project(project_id: int, patch: ProjectPatch) -> Project:
    try:
        return projects.update_project(project_id, patch)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.delete("/projects/{project_id}", status_code=204)
def delete_project(project_id: int) -> Response:
    try:
        projects.delete_project(project_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    return Response(status_code=204)


# ------------------------------------------------------------------------------------------------
# Repos
# ------------------------------------------------------------------------------------------------
@router.post("/projects/{project_id}/repos", response_model=Project)
def add_repo(project_id: int, req: ProjectRepoAdd) -> Project:
    try:
        return projects.add_repo(project_id, req.repo)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:      # unparseable, or GitHub says it doesn't exist
        raise HTTPException(422, str(e)) from e


@router.delete("/projects/{project_id}/repos/{owner}/{repo}", response_model=Project)
def remove_repo(project_id: int, owner: str, repo: str) -> Project:
    try:
        return projects.remove_repo(project_id, f"{owner}/{repo}")
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


# ------------------------------------------------------------------------------------------------
# Papers
# ------------------------------------------------------------------------------------------------
@router.post("/projects/{project_id}/papers", response_model=Project)
def add_papers(project_id: int, req: ProjectPapersAdd) -> Project:
    try:
        return projects.add_papers(project_id, req.paper_ids, req.role)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


@router.patch("/projects/{project_id}/papers/{paper_id:path}", response_model=ProjectPaper)
def patch_project_paper(project_id: int, paper_id: str, patch: ProjectPaperPatch) -> ProjectPaper:
    try:
        return projects.update_project_paper(project_id, paper_id, patch)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


@router.delete("/projects/{project_id}/papers/{paper_id:path}", status_code=204)
def remove_project_paper(project_id: int, paper_id: str) -> Response:
    try:
        projects.remove_project_paper(project_id, paper_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    return Response(status_code=204)


@router.post("/projects/{project_id}/import", response_model=ImportResult)
def import_into_project(project_id: int, req: ProjectImportRequest) -> ImportResult:
    try:
        return projects.import_into_project(project_id, req)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


# ------------------------------------------------------------------------------------------------
# Export & suggestions
# ------------------------------------------------------------------------------------------------
@router.get("/projects/{project_id}/bibtex")
def export_bibtex(project_id: int, role: Literal["cite", "related"] | None = None) -> Response:
    try:
        filename, text = projects.export_bibtex(project_id, role)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    return Response(
        content=text.encode("utf-8"),
        media_type=BIBTEX_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


@router.get("/projects/{project_id}/suggestions", response_model=list[SearchHit])
def project_suggestions(project_id: int, limit: int = Query(default=10, ge=1, le=50)) -> list[SearchHit]:
    try:
        return projects.suggestions(project_id, limit)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


# ------------------------------------------------------------------------------------------------
# Paper BibTeX (registered before the generic /papers/{paper_id:path} routes)
# ------------------------------------------------------------------------------------------------
def _paper_id(ref: str) -> str:
    pid = papers.resolve_paper_id(ref)
    if pid is None:
        raise HTTPException(404, f"paper not found: {ref}")
    return pid


@router.get("/papers/{paper_id:path}/bibtex", response_model=PaperBibtex)
def get_paper_bibtex(paper_id: str) -> PaperBibtex:
    return bibtex.get_paper_bibtex(_paper_id(paper_id))


@router.put("/papers/{paper_id:path}/bibtex", response_model=PaperBibtex)
def put_paper_bibtex(paper_id: str, req: PaperBibtexUpdate) -> PaperBibtex:
    pid = _paper_id(paper_id)
    try:
        return bibtex.update_paper_bibtex(pid, req)
    except bibtex.CiteKeyConflict as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.post("/papers/{paper_id:path}/bibtex/refresh", response_model=PaperBibtex)
def refresh_paper_bibtex(paper_id: str) -> PaperBibtex:
    return bibtex.refresh_paper_bibtex(_paper_id(paper_id))
