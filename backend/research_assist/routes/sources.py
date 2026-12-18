"""Document source endpoints (docs/SOURCES.md "HTTP API"): Google Drive folders/files and git repositories.

POST /api/sources looks the Drive file/folder up through the agent harness while the user waits (a
short wait for a free agent slot): 503 with Retry-After when the agent is busy, 502 when Drive can't be
reached through the harness, 422 when the link is invalid or Drive can't open it. Adding a source queues its
first sync. Tokens are accepted on create/patch and never returned (DocSource.has_token).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Response

from .. import drive, jobs, sources
from ..models import DocSource, DocSourceCreate, DocSourcePatch, Job

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["sources"])

BUSY_RETRY_AFTER_S = 30


@router.get("/sources", response_model=list[DocSource])
def list_sources() -> list[DocSource]:
    return sources.list_sources()


@router.post("/sources", response_model=DocSource, status_code=201)
def create_source(req: DocSourceCreate) -> DocSource:
    try:
        src = sources.create_source(req)
    except sources.SourceExists as e:
        raise HTTPException(409, str(e)) from None
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    except drive.DriveBusy as e:
        raise HTTPException(503, str(e), headers={"Retry-After": str(BUSY_RETRY_AFTER_S)}) from None
    except drive.DriveError as e:
        raise HTTPException(502, str(e)) from None
    sources.submit(src.id)
    return sources.get_source(src.id) or src


@router.patch("/sources/{source_id}", response_model=DocSource)
def update_source(source_id: int, patch: DocSourcePatch) -> DocSource:
    before = sources.get_source(source_id)
    if before is None:
        raise HTTPException(404, f"source not found: {source_id}")
    try:
        src = sources.update_source(source_id, patch)
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    # What gets pulled changed (or the source came back on): pull now rather than at the next schedule.
    if src.enabled and (src.options != before.options or (patch.token or "").strip() or not before.enabled):
        sources.submit(source_id)
        src = sources.get_source(source_id) or src
    return src


@router.delete("/sources/{source_id}", status_code=204)
def delete_source(source_id: int) -> Response:
    try:
        sources.delete_source(source_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    return Response(status_code=204)


@router.post("/sources/{source_id}/sync", response_model=Job, status_code=202)
def sync_source(source_id: int) -> Job:
    if sources.get_source(source_id) is None:
        raise HTTPException(404, f"source not found: {source_id}")
    job_id = jobs.submit("sources_sync", {"source_id": source_id}, trigger="manual")
    return Job(**(jobs.get_job(job_id) or {}))
