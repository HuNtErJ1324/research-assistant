"""Library maintenance jobs.

* 'enrich' — fill arXiv metadata (title, authors, abstract, dates, categories) for papers that have an
  arXiv id but no abstract or no successful metadata fetch yet. Never touches user fields (notes, tags,
  status, priority, rating). Ids arXiv doesn't know are skipped for a week. Chains 'embed' when
  anything changed. Args: {"paper_ids"?: [...]} to restrict the candidates.
* 'embed' — (re)compute embeddings for papers whose vector is missing or stale; the first run downloads
  the embedding model (~65 MB). Args: {"paper_ids"?: [...]}.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from . import arxiv, db, embeddings, jobs, papers

log = logging.getLogger(__name__)

MISSING_KV = "enrich:missing"        # {arxiv_id: iso time arXiv last said "unknown id"}
MISSING_RETRY = timedelta(days=7)
_COMPARE = ("title", "authors", "abstract", "published_date", "updated_date", "categories")


def _recently_missing() -> dict[str, str]:
    data = db.get_kv(MISSING_KV, {}) or {}
    cutoff = datetime.now(UTC) - MISSING_RETRY
    return {k: v for k, v in data.items() if (db.parse_iso(v) or cutoff) > cutoff}


def _candidates(paper_ids: list[str] | None) -> list[str]:
    sql = (
        "SELECT arxiv_id FROM papers WHERE arxiv_id IS NOT NULL "
        "AND (abstract = '' OR metadata_fetched_at IS NULL)"
    )
    rows = db.conn().execute(sql + " ORDER BY added_at DESC").fetchall()
    ids = [r["arxiv_id"] for r in rows]
    if paper_ids is not None:
        wanted = set(paper_ids)
        ids = [i for i in ids if i in wanted]
    return ids


@jobs.job("enrich", "Fetch missing arXiv metadata (abstracts, authors, dates) for library papers")
def run_enrich(ctx: jobs.JobContext) -> dict[str, Any]:
    requested = ctx.args.get("paper_ids")
    missing = _recently_missing()
    ids = [i for i in _candidates(requested) if i not in missing or requested]
    if not ids:
        ctx.progress("all papers already have arXiv metadata")
        return {"candidates": 0, "updated": 0, "not_found": 0}
    batches = [ids[i:i + arxiv.BATCH_SIZE] for i in range(0, len(ids), arxiv.BATCH_SIZE)]
    ctx.progress(f"{len(ids)} papers need arXiv metadata ({len(batches)} request{'s' * (len(batches) > 1)})")
    updated = 0
    not_found: list[str] = []
    errors: list[str] = []
    for n, batch in enumerate(batches, start=1):
        try:
            metas = arxiv.fetch_metadata(batch)
        except arxiv.ArxivError as e:
            errors.append(str(e))
            ctx.log(f"batch {n}/{len(batches)} failed: {e}")
            break
        for aid in batch:
            meta = metas.get(aid)
            if meta is None:
                not_found.append(aid)
                continue
            before = papers.get_paper(aid)
            papers.upsert_paper(papers.fields_from_meta(meta), origin="system")
            after = papers.get_paper(aid)
            if before is None or after is None or any(before[k] != after[k] for k in _COMPARE):
                updated += 1
        ctx.progress(f"batch {n}/{len(batches)}: {len(metas)} found, {updated} papers updated so far")
    if not_found:
        now = db.now_iso()
        db.set_kv(MISSING_KV, {**missing, **{aid: now for aid in not_found}})
        ctx.log(f"arXiv doesn't know {len(not_found)} ids: {', '.join(not_found[:20])}")
    if errors and updated == 0 and len(not_found) == 0:
        raise RuntimeError(f"arXiv unavailable: {errors[0]}")
    if updated:
        ctx.chain("embed")
    ctx.progress(f"done: {updated} updated, {len(not_found)} not on arXiv" + (" (stopped early: arXiv error)" if errors else ""))
    return {"candidates": len(ids), "updated": updated, "not_found": len(not_found), "errors": errors}


@jobs.job("embed", "Compute embeddings for semantic search (first run downloads the model, ~65 MB)")
def run_embed(ctx: jobs.JobContext) -> dict[str, Any]:
    if not db.get_settings().semantic_search:
        ctx.progress("semantic search is turned off in settings; nothing to do")
        return {"embedded": 0, "skipped": "semantic search disabled"}
    if not embeddings.model_loaded():
        ctx.progress(f"loading embedding model {embeddings.MODEL_NAME} (the first run downloads ~65 MB)")
    if not embeddings.available(allow_download=True):
        reason = embeddings.last_error() or "embedding model unavailable"
        ctx.progress(f"embedding model unavailable: {reason}")
        raise RuntimeError(f"embedding model unavailable: {reason}")
    paper_ids = ctx.args.get("paper_ids")
    ctx.progress("checking which papers need embeddings")
    n = embeddings.ensure_paper_embeddings(paper_ids, progress=ctx.progress)
    total = embeddings.indexed_count()
    ctx.progress(f"done: embedded {n} papers ({total} indexed with {embeddings.model_name()})")
    return {"embedded": n, "indexed": total, "model": embeddings.model_name()}
