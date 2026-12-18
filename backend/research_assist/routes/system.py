"""System endpoints: health, identity, status, settings, jobs."""

from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request

from .. import __version__, claude_cli, db, demo, jobs, scheduler
from ..config import get_config
from ..models import (
    AlphaxivStatus, AppSettings, ClaudeStatus, DemoClearResult, DemoSeedResult, DemoStatus, Job, Me, SettingsPatch,
    SystemStatus,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["system"])

# Job kinds the UI may trigger directly via POST /api/jobs/{kind}.
TRIGGERABLE = {
    "alphaxiv_sync", "alphaxiv_outbox", "enrich", "embed", "github_refresh",
    "interests_seed", "interests_suggest", "brief", "maintenance",
    "zotero_sync", "zotero_push", "bibtex_fill",
    "fulltext", "passages_embed", "alphaxiv_notes_sync", "sources_sync",
}
# Kinds that only run through the agent harness (what each does, for the refusal): refused with 503 and what
# to do while the harness is missing or signed out, instead of starting a job that can only fail. The brief
# has a fallback without the agent, and github_refresh only skips its summaries.
NEEDS_CLAUDE = {
    "alphaxiv_sync": "alphaXiv sync",
    "alphaxiv_outbox": "Pushing changes to alphaXiv",
    "alphaxiv_notes_sync": "Importing alphaXiv notes",
    "interests_seed": "Seeding interests",
    "interests_suggest": "Suggesting interests",
}
# Args of a run started by hand: Fetch missing full texts also fetches the sample library's PDFs, which the
# scheduled sweep leaves alone (fulltext.py).
MANUAL_ARGS: dict[str, dict] = {"fulltext": {"include_sample": True}}


@router.get("/health")
def health() -> dict:
    return {"ok": True, "version": __version__}


@router.get("/me", response_model=Me)
def me(request: Request) -> Me:
    ident = getattr(request.state, "identity", None)
    if isinstance(ident, Me):
        return ident
    cfg = get_config()
    return Me(login=None, via="dev" if cfg.dev_no_auth else "local", auth=cfg.auth_mode)


def _alphaxiv_status() -> AlphaxivStatus:
    c = db.conn()
    last = jobs.last_job("alphaxiv_sync")
    last_ok = jobs.last_job("alphaxiv_sync", status="succeeded")
    return AlphaxivStatus(
        last_sync_at=(last_ok or {}).get("finished_at"),
        last_sync_status=(last or {}).get("status"),
        last_sync_error=(last or {}).get("error") if (last or {}).get("status") == "failed" else None,
        paper_count=c.execute("SELECT count(*) FROM papers WHERE in_alphaxiv = 1").fetchone()[0],
        folder_count=c.execute("SELECT count(*) FROM folders").fetchone()[0],
        pending_outbox=c.execute("SELECT count(*) FROM alphaxiv_outbox WHERE status='pending'").fetchone()[0],
        failed_outbox=c.execute("SELECT count(*) FROM alphaxiv_outbox WHERE status='failed'").fetchone()[0],
    )


@router.get("/status", response_model=SystemStatus)
def status() -> SystemStatus:
    c = db.conn()
    s = db.get_settings()
    today = db.today_local().isoformat()
    brief_row = c.execute("SELECT status FROM briefs WHERE date = ?", (today,)).fetchone()
    gh_connected, gh_login = False, None
    try:
        from .. import github

        gh_connected = bool(github.is_connected())
        gh_login = github.connected_login()
    except Exception:
        pass
    emb_model = None
    try:
        from .. import embeddings

        emb_model = embeddings.model_name() if s.semantic_search else None
    except Exception:
        pass
    return SystemStatus(
        version=__version__,
        now=datetime.now(db.tz()).isoformat(timespec="seconds"),
        timezone=s.timezone,
        timezone_auto=db.timezone_is_automatic(),
        library_count=c.execute("SELECT count(*) FROM papers WHERE status != 'inbox'").fetchone()[0],
        inbox_count=c.execute("SELECT count(*) FROM papers WHERE status = 'inbox'").fetchone()[0],
        alphaxiv=_alphaxiv_status(),
        github_connected=gh_connected,
        github_login=gh_login,
        brief_today=brief_row["status"] if brief_row else "none",
        next_brief_at=scheduler.next_brief_at(),
        embeddings_indexed=c.execute("SELECT count(*) FROM embeddings").fetchone()[0],
        embeddings_model=emb_model,
        jobs_running=[Job(**j) for j in jobs.list_jobs(limit=20, status="running")],
        claude_available=claude_cli.claude_available(),
        claude=_claude_status(),
        auth_mode=get_config().auth_mode,
        in_container=get_config().in_container,
        demo=DemoStatus(**d) if (d := demo.summary()) else None,
    )


def _claude_status(*, refresh: bool = False) -> ClaudeStatus:
    state, detail = claude_cli.connection_state(refresh=refresh)
    return ClaudeStatus(state=state, detail=detail)


@router.post("/demo/seed", response_model=DemoSeedResult)
def seed_demo() -> DemoSeedResult:
    """Load the sample library (demo.py; 409 while it is loaded) and index it for semantic search."""
    try:
        counts = demo.seed()
    except demo.DemoError as e:
        raise HTTPException(409, str(e)) from e
    for kind in ("embed", "passages_embed"):
        if kind in jobs.registered_kinds():
            jobs.submit(kind, trigger="chain")
    return DemoSeedResult(**counts)


@router.post("/demo/clear", response_model=DemoClearResult)
def clear_demo() -> DemoClearResult:
    """Remove the sample library (demo.py). Papers alphaXiv, Zotero or your own projects also have stay."""
    return DemoClearResult(**demo.clear())


@router.post("/claude/check", response_model=ClaudeStatus)
def check_claude() -> ClaudeStatus:
    """Ask the harness again whether it is signed in (Settings → Connections → Agent harness → Check
    again). When it is and the last alphaXiv run failed, start an alphaXiv sync to test the connector (its
    job id comes back)."""
    status = _claude_status(refresh=True)
    if status.state == "no_connector" and "alphaxiv_sync" in jobs.registered_kinds():
        status.job_id = jobs.submit("alphaxiv_sync", trigger="manual")
    return status


@router.get("/settings", response_model=AppSettings)
def get_settings() -> AppSettings:
    return db.get_settings()


@router.put("/settings", response_model=AppSettings)
def put_settings(patch: SettingsPatch) -> AppSettings:
    if patch.timezone is not None:
        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(patch.timezone)
        except Exception as e:
            raise HTTPException(422, f"unknown timezone {patch.timezone!r}") from e
    settings = db.update_settings(patch)
    if patch.timezone is not None:
        try:
            demo.follow_timezone()   # the sample library's "today" moves with the zone
        except Exception as e:  # noqa: BLE001 - the setting is saved either way
            log.warning("could not move the sample library to %s: %s", patch.timezone, e)
    return settings


@router.get("/jobs", response_model=list[Job])
def list_jobs(limit: int = 50, kind: str | None = None, status: str | None = None) -> list[Job]:
    return [Job(**j) for j in jobs.list_jobs(limit=min(max(limit, 1), 200), kind=kind, status=status)]


@router.get("/jobs/{job_id}", response_model=Job)
def get_job(job_id: int) -> Job:
    j = jobs.get_job(job_id)
    if j is None:
        raise HTTPException(404, "job not found")
    return Job(**j)


@router.post("/jobs/{kind}", response_model=Job, status_code=202)
def trigger_job(kind: str) -> Job:
    if kind not in TRIGGERABLE or kind not in jobs.registered_kinds():
        raise HTTPException(404, f"unknown job kind {kind!r}")
    if kind in NEEDS_CLAUDE and (reason := claude_cli.unavailable_reason(NEEDS_CLAUDE[kind])):
        raise HTTPException(503, reason)
    job_id = jobs.submit(kind, MANUAL_ARGS.get(kind), trigger="manual")
    return Job(**(jobs.get_job(job_id) or {}))
