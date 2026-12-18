"""Zotero endpoints (docs/PROJECTS.md "Zotero sync"): status, connect/disconnect, collections, project links.

Errors: 400 for a rejected/unsuitable key or an impossible link request (detail says what to do), 404 for
an unknown project, 409 when a collection is already linked to another project, 502 when Zotero itself
fails. The API key is never echoed back.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException

from .. import db, zotero
from ..models import (
    Project,
    ProjectZoteroLink,
    ZoteroCollection,
    ZoteroConnectRequest,
    ZoteroStatus,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["zotero"])


def _project(project_id: int) -> Project:
    from .. import projects  # lazy: projects.py imports this module's peers

    project = projects.get_project(project_id)
    if project is None:
        raise HTTPException(404, f"project not found: {project_id}")
    return project


def _require_project(project_id: int) -> None:
    if db.conn().execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
        raise HTTPException(404, f"project not found: {project_id}")


@router.get("/zotero", response_model=ZoteroStatus)
def get_status() -> ZoteroStatus:
    return zotero.get_status()


@router.post("/zotero/connect", response_model=ZoteroStatus)
def connect(req: ZoteroConnectRequest) -> ZoteroStatus:
    try:
        return zotero.connect(req.api_key, req.default_status)
    except zotero.ZoteroAuthError as e:
        raise HTTPException(400, str(e)) from None
    except zotero.ZoteroError as e:
        raise HTTPException(502, f"could not check the key with Zotero: {e}") from None


@router.post("/zotero/disconnect", response_model=ZoteroStatus)
def disconnect() -> ZoteroStatus:
    return zotero.disconnect()


@router.get("/zotero/collections", response_model=list[ZoteroCollection])
def list_collections() -> list[ZoteroCollection]:
    return zotero.list_collections()


@router.post("/projects/{project_id}/zotero", response_model=Project)
def link_project(project_id: int, req: ProjectZoteroLink) -> Project:
    _require_project(project_id)
    if req.create == bool(req.collection_key):
        raise HTTPException(400, "send either {collection_key} to link an existing collection or {create: true}")
    try:
        if req.create:
            zotero.create_project_collection(project_id)
        else:
            zotero.link_project(project_id, str(req.collection_key))
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    except zotero.ZoteroLinkError as e:
        raise HTTPException(e.status_code, str(e)) from None
    except zotero.ZoteroAuthError as e:
        raise HTTPException(400, str(e)) from None
    except zotero.ZoteroError as e:
        raise HTTPException(502, str(e)) from None
    return _project(project_id)


@router.delete("/projects/{project_id}/zotero", response_model=Project)
def unlink_project(project_id: int) -> Project:
    _require_project(project_id)
    try:
        zotero.unlink_project(project_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    return _project(project_id)
