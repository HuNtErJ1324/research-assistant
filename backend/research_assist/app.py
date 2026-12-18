"""FastAPI application factory.

Router order matters: paper ids may contain "/" (old-style arXiv ids such as "hep-th/9901001"), so
the generic /api/papers/{paper_id:path} routes are registered LAST, after every more specific
/api/papers/{paper_id:path}/<suffix> route that other modules define.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, alphaxiv, db, demo, jobs, scheduler
from .config import get_config

log = logging.getLogger("research_assist")


def _register_job_modules() -> None:
    """Import every module that registers job kinds (jobs.job decorators run at import)."""
    from . import (  # noqa: F401
        annotations,
        bibtex,
        brief,
        documents,
        embeddings,
        fulltext,
        github,
        interests,
        library_jobs,
        maintenance,
        passages,
        projects,
        sources,
        sync,
        zotero,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = get_config()
    from .auth import redact_access_log

    redact_access_log()   # after uvicorn set up its loggers
    db.init_db()
    recovered = jobs.recover_interrupted()
    if recovered:
        log.info("marked %d interrupted jobs as failed", recovered)
    # Their "Ask this paper" questions would otherwise stay 'running' (and the open paper keep polling)
    # until the next sync or question; every job they could belong to was just failed, so any age counts.
    stale_qa = alphaxiv.fail_stale_questions(min_age=timedelta(0))
    if stale_qa:
        log.info("marked %d interrupted paper questions as failed", stale_qa)
    # First start of an empty database: load the sample library (RA_DEMO=0 skips it; demo.py).
    if demo.autoseed():
        log.info("loaded the sample library (remove it from the banner, or: research-assist demo clear)")
    try:
        demo.follow_timezone()   # loaded under another zone (e.g. RA_TIMEZONE was set since)
    except Exception as e:  # noqa: BLE001 - never block startup
        log.warning("could not move the sample library to this timezone: %s", e)
    if not cfg.disable_scheduler:
        scheduler.start()
        _submit_startup_jobs()
    try:
        async with app.state.mcp.session_manager.run():
            yield
    finally:
        scheduler.stop()
        jobs.shutdown()


def _submit_startup_jobs() -> None:
    """Index papers and passages that have no vectors yet (e.g. after a restart mid-import, or first deploy)."""
    try:
        c = db.conn()
        papers = c.execute("SELECT count(*) FROM papers").fetchone()[0]
        embedded = c.execute("SELECT count(*) FROM embeddings").fetchone()[0]
        if papers > embedded and "embed" in jobs.registered_kinds():
            jobs.submit("embed", trigger="startup")
        unembedded = c.execute("SELECT 1 FROM chunks WHERE vector IS NULL LIMIT 1").fetchone()
        if unembedded and "passages_embed" in jobs.registered_kinds():
            jobs.submit("passages_embed", trigger="startup")
    except Exception as e:  # noqa: BLE001 - never block startup
        log.warning("startup jobs not submitted: %s", e)


def create_app() -> FastAPI:
    cfg = get_config()
    db.init_db()
    _register_job_modules()

    app = FastAPI(title="Research Assist", version=__version__, lifespan=lifespan)

    from .auth import AuthMiddleware

    app.add_middleware(AuthMiddleware)

    from .routes import alphaxiv as r_alphaxiv
    from .routes import briefs as r_briefs
    from .routes import documents as r_documents
    from .routes import fulltext as r_fulltext
    from .routes import papers as r_papers
    from .routes import projects as r_projects
    from .routes import signals as r_signals
    from .routes import sources as r_sources
    from .routes import system as r_system
    from .routes import zotero as r_zotero

    # Specific routes first; r_papers (generic /api/papers/{paper_id:path}) must stay last.
    app.include_router(r_system.router)
    app.include_router(r_briefs.router)
    app.include_router(r_signals.router)
    app.include_router(r_alphaxiv.router)
    app.include_router(r_zotero.router)
    app.include_router(r_documents.router)
    app.include_router(r_sources.router)
    app.include_router(r_fulltext.router)    # /api/papers/{id:path}/text routes
    app.include_router(r_projects.router)    # includes /api/papers/{id:path}/bibtex routes
    app.include_router(r_papers.router)

    # MCP for coding agents (docs/MCP.md): POST /mcp, behind the same auth middleware as the API.
    from . import mcp_server

    app.state.mcp = mcp_server.build_server()
    app.router.routes.extend(mcp_server.http_routes(app.state.mcp))

    @app.exception_handler(LookupError)
    async def _not_found(_req, exc: LookupError):  # noqa: ANN001
        return JSONResponse({"detail": str(exc) or "not found"}, status_code=404)

    _mount_frontend(app, cfg.frontend_dist)
    return app


def _mount_frontend(app: FastAPI, dist: Path) -> None:
    index = dist / "index.html"
    if not index.exists():
        @app.get("/", include_in_schema=False)
        def _no_frontend():
            return JSONResponse(
                {"detail": "frontend not built; run `npm run build` in frontend/ (API is under /api)"},
                status_code=503,
            )
        return

    assets = dist / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def _spa(full_path: str):
        if full_path.startswith(("api/", "feed/")):
            return JSONResponse({"detail": "not found"}, status_code=404)
        candidate = (dist / full_path).resolve()
        if full_path and candidate.is_file() and dist.resolve() in candidate.parents:
            return FileResponse(candidate)
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
