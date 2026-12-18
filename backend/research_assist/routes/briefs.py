"""Briefs endpoints (docs/API.md "Briefs") and the Atom feed at /feed/briefs.atom.

The router has no prefix because it serves both /api/briefs/... and /feed/... ; /api/briefs/today and
/api/briefs/generate are declared before /api/briefs/{date}.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response

from .. import brief, db, jobs
from ..config import get_config
from ..models import Brief, BriefItem, BriefSummary, FeedbackRequest, GenerateBriefRequest, Job

router = APIRouter(tags=["briefs"])


def _date(value: str | None) -> str:
    try:
        return brief.parse_date(value).isoformat()
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@router.get("/api/briefs", response_model=list[BriefSummary])
def list_briefs(limit: int = 30) -> list[BriefSummary]:
    return brief.list_briefs(limit=min(max(limit, 1), 366))


@router.get("/api/briefs/today", response_model=Brief)
def today_brief() -> Brief:
    date = db.today_local().isoformat()
    b = brief.get_brief(date)
    if b is None:
        raise HTTPException(404, f"no brief for today ({date}) yet")
    return b


@router.post("/api/briefs/generate", response_model=Job, status_code=202)
def generate_brief(req: GenerateBriefRequest) -> Job:
    args: dict = {"date": _date(req.date)}
    if req.force:
        args["force"] = True
    job_id = jobs.submit("brief", args, trigger="manual")
    job = jobs.get_job(job_id)
    if job is None:  # pragma: no cover - the row was just written
        raise HTTPException(500, "could not start the brief job")
    return Job(**job)


@router.post("/api/briefs/items/{item_id}/feedback", response_model=BriefItem)
def set_feedback(item_id: int, req: FeedbackRequest) -> BriefItem:
    try:
        return brief.set_feedback(item_id, req.feedback)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e


@router.get("/api/briefs/{date}", response_model=Brief)
def get_brief(date: str) -> Brief:
    b = brief.get_brief(_date(date))
    if b is None:
        raise HTTPException(404, f"no brief for {date}")
    return b


@router.get("/feed/briefs.atom", include_in_schema=False)
def atom_feed(request: Request) -> Response:
    base_url = get_config().public_url or str(request.base_url).rstrip("/")
    xml = brief.render_atom(brief.feed_briefs(), base_url)
    return Response(content=xml, media_type="application/atom+xml; charset=utf-8")
