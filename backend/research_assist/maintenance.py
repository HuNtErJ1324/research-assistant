"""Daily housekeeping job."""

from __future__ import annotations

from . import claude_cli, db, jobs


@jobs.job("maintenance", "Prune old jobs, caches and headless agent run transcripts; backfill metadata")
def run_maintenance(ctx: jobs.JobContext) -> dict:
    removed_sessions = claude_cli.prune_sessions(max_age_days=3)
    removed_jobs = jobs.prune_jobs(keep_days=30)
    removed_cache = db.conn().execute(
        "DELETE FROM discover_cache WHERE created_at < strftime('%Y-%m-%dT%H:%M:%SZ','now','-2 days')"
    ).rowcount
    ctx.log(f"pruned {removed_sessions} sessions, {removed_jobs} jobs, {removed_cache} cache rows")
    ctx.chain("enrich")
    ctx.chain("embed")
    return {"sessions": removed_sessions, "jobs": removed_jobs, "cache": removed_cache}
