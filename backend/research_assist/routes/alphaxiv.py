"""alphaXiv endpoints (docs/API.md "alphaXiv"): AI overview, Ask this paper, discovery search/feeds, save.

Bridge failures map to 503 when the agent harness / the alphaXiv connector is unavailable on the server
(the detail says how to fix it) or the agent is busy with other runs (with Retry-After; the synchronous
routes wait only alphaxiv.INTERACTIVE_SLOT_WAIT_S for a free agent slot), and 502 for other upstream
failures.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from .. import alphaxiv, arxiv, db, jobs, papers
from ..models import (
    AskRequest,
    DiscoverRequest,
    DiscoverResponse,
    Overview,
    PaperDetail,
    PaperQA,
    PaperStatus,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["alphaxiv"])


class DiscoverSaveRequest(BaseModel):
    arxiv_id: str
    status: PaperStatus = "to_read"
    push_to_alphaxiv: bool = True


class PaperQAStarted(PaperQA):
    """PaperQA plus the id of the job answering it (poll GET /api/jobs/{job_id})."""

    job_id: int | None = None


BUSY_RETRY_AFTER_S = 30


def _bridge_error(e: alphaxiv.AlphaxivError) -> HTTPException:
    if isinstance(e, alphaxiv.AlphaxivBusy):
        return HTTPException(503, str(e), headers={"Retry-After": str(BUSY_RETRY_AFTER_S)})
    return HTTPException(503 if isinstance(e, alphaxiv.AlphaxivUnavailable) else 502, str(e))


def _resolve(paper_id: str) -> str:
    pid = papers.resolve_paper_id(paper_id)
    if pid is None:
        raise HTTPException(404, f"paper not found: {paper_id}")
    return pid


@router.get("/papers/{paper_id:path}/overview", response_model=Overview)
def get_overview(paper_id: str, refresh: bool = False) -> Overview:
    pid = _resolve(paper_id)
    try:
        return alphaxiv.get_overview(pid, refresh=refresh)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except alphaxiv.AlphaxivError as e:
        raise _bridge_error(e) from e


@router.post("/papers/{paper_id:path}/ask", response_model=PaperQAStarted)
def ask(paper_id: str, req: AskRequest) -> PaperQAStarted:
    pid = _resolve(paper_id)
    question = req.question.strip()
    if len(question) < 3:
        raise HTTPException(422, "question is too short")
    alphaxiv.fail_stale_questions()
    try:
        qa = alphaxiv.ask_paper(pid, question)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except alphaxiv.AlphaxivError as e:   # harness missing or signed out: nothing was started
        raise _bridge_error(e) from e
    row = alphaxiv.get_qa(qa.id) or {}
    return PaperQAStarted(**qa.model_dump(), job_id=row.get("job_id"))


@router.post("/discover", response_model=DiscoverResponse)
def discover(req: DiscoverRequest) -> DiscoverResponse:
    try:
        results, cached = alphaxiv.discover_cached(req.question, req.keywords, req.prioritize)
    except alphaxiv.AlphaxivError as e:
        raise _bridge_error(e) from e
    return DiscoverResponse(results=results, cached=cached)


@router.get("/discover/feed", response_model=DiscoverResponse)
def discover_feed(
    kind: Literal["hot", "for_you"] = "hot",
    limit: int = Query(default=30, ge=1, le=200),
) -> DiscoverResponse:
    try:
        results, cached = alphaxiv.feed_cached(kind, limit)
    except alphaxiv.AlphaxivError as e:
        raise _bridge_error(e) from e
    except arxiv.ArxivError as e:
        raise HTTPException(502, f"arXiv is unavailable: {e}") from e
    return DiscoverResponse(results=results, cached=cached)


def _submit_embed(paper_id: str) -> None:
    if "embed" not in jobs.registered_kinds():
        return
    try:
        jobs.submit("embed", {"paper_ids": [paper_id]}, trigger="chain")
    except Exception as e:  # noqa: BLE001 - best effort; the daily maintenance job catches up
        log.warning("could not submit embed job: %s", e)


@router.post("/discover/save", response_model=PaperDetail)
def discover_save(req: DiscoverSaveRequest) -> PaperDetail:
    aid = arxiv.normalize_arxiv_id(req.arxiv_id)
    if aid is None:
        raise HTTPException(422, f"not an arXiv id: {req.arxiv_id!r}")
    existing = papers.resolve_paper_id(aid)
    changed = False
    if existing is not None:
        row = papers.get_paper(existing)
        if row is not None and row["status"] == "inbox" and req.status != "inbox":
            papers.upsert_paper({"id": existing}, origin="ui", status=req.status)
            changed = True
        pid = existing
    else:
        try:
            meta = arxiv.fetch_metadata([aid]).get(aid)
        except arxiv.ArxivError as e:
            raise HTTPException(502, f"arXiv is unavailable: {e}") from e
        if meta is None:
            raise HTTPException(404, f"arXiv has no paper {aid}")
        fields: dict[str, Any] = {**papers.fields_from_meta(meta), "source": "discover"}
        pid, changed = papers.upsert_paper(fields, origin="ui", status=req.status)
        if changed:
            _submit_embed(pid)
    if changed and req.push_to_alphaxiv and db.get_settings().alphaxiv_two_way_sync:
        papers.push_status_if_enabled(pid)
    detail = papers.get_detail(pid)
    if detail is None:  # pragma: no cover - deleted concurrently
        raise HTTPException(404, f"paper not found: {aid}")
    return detail
