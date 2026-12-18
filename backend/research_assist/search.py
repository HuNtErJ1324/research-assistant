"""Library search (FTS5 BM25 + embeddings, fused with reciprocal-rank fusion) and profile ranking.

search_papers: no `q` → filtered SQL listing; `mode=keyword` → FTS5 only (paginated in SQL);
`semantic` → cosine similarity only; `hybrid` (default) → RRF (k=60) of the top 200 of each.
Only papers that clear the model's match cutoff (embeddings.match_cutoff) count as semantic matches;
the nearest neighbours of an unrelated query are not matches. Hybrid results are the keyword (FTS)
matches plus those semantic matches, whatever the sort, and `total` counts exactly that set.
Semantic modes fall back to keyword when embeddings are unavailable. User query text is always
sanitised into a safe FTS5 expression, so syntax errors never reach the API.
"""

from __future__ import annotations

import html
import logging
import re
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import numpy as np

from . import db, embeddings, papers
from .models import PaperList, PaperSummary, SearchHit, SearchMode

log = logging.getLogger(__name__)

RRF_K = 60
CANDIDATES = 200
# bm25 column weights: title, authors, abstract, notes, tags, overview, annotations (highlights + notes)
_BM25 = "bm25(papers_fts, 6.0, 2.0, 1.0, 2.0, 3.0, 0.5, 1.5)"
_MARK_OPEN, _MARK_CLOSE = "", ""   # private-use sentinels, replaced after escaping
_SNIPPET = f"snippet(papers_fts, 2, '{_MARK_OPEN}', '{_MARK_CLOSE}', '…', 32)"
_FTS_OPERATORS = {"AND", "OR", "NOT", "NEAR"}
SORTS = ("relevance", "added", "published", "priority", "status_changed", "title")
DEFAULT_EXCLUDED = ("inbox", "archived")

_STOPWORDS = frozenset(
    "a an and are as at be by for from has have in into is it its of on or that the their this to via "
    "we with without using use based towards toward our can how what when which new paper approach "
    "method methods model models learning".split()
)


# ------------------------------------------------------------------------------------------------
# Query helpers
# ------------------------------------------------------------------------------------------------
def fts_query(q: str | None) -> str | None:
    """User text → safe FTS5 MATCH expression, or None if nothing searchable remains.

    Words become prefix terms ("word"*; words under 3 characters match exactly), hyphenated or dotted
    words become phrases ("on-policy" → "on policy"*), "quoted phrases" match exactly; FTS operators and
    special characters are dropped; terms are implicitly AND-ed.
    """
    if not q:
        return None
    parts: list[str] = []
    for m in re.finditer(r'"([^"]*)"|([^\s"]+)', q):
        if m.group(1) is not None:
            words = re.findall(r"\w+", m.group(1))
            if words:
                parts.append('"' + " ".join(words) + '"')
            continue
        words = re.findall(r"\w+", m.group(2))
        if not words or (len(words) == 1 and words[0] in _FTS_OPERATORS):
            continue
        prefix = "*" if len(words[-1]) >= 3 else ""
        parts.append('"' + " ".join(words) + '"' + prefix)
    return " ".join(parts) or None


def render_snippet(raw: str | None) -> str | None:
    """HTML-escape an FTS snippet and turn the sentinels into <mark> tags."""
    if not raw:
        return None
    return html.escape(raw, quote=False).replace(_MARK_OPEN, "<mark>").replace(_MARK_CLOSE, "</mark>")


def _filters(
    status: list[str] | None, folder: str | None, tag: str | None, source: str | None, project: int | None = None
) -> tuple[str, list[Any]]:
    """SQL boolean expression over alias `p` plus params."""
    where: list[str] = []
    params: list[Any] = []
    sts = [s for s in (status or []) if s]
    if not sts:
        where.append(f"p.status NOT IN ({','.join('?' * len(DEFAULT_EXCLUDED))})")
        params += DEFAULT_EXCLUDED
    elif "all" not in sts:
        where.append(f"p.status IN ({','.join('?' * len(sts))})")
        params += sts
    if folder:
        where.append("p.id IN (SELECT paper_id FROM paper_folders WHERE folder_id = ?)")
        params.append(folder)
    if tag:
        norm = papers.normalize_tags([tag])
        where.append(
            "EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(p.tags) THEN p.tags ELSE '[]' END) j "
            "WHERE j.value = ?)"
        )
        params.append(norm[0] if norm else tag)
    if source:
        where.append("p.source = ?")
        params.append(source)
    if project is not None:
        where.append("p.id IN (SELECT paper_id FROM project_papers WHERE project_id = ?)")
        params.append(int(project))
    return (" AND ".join(where) or "1"), params


def _order_sql(sort: str, desc: bool) -> str:
    d = "DESC" if desc else "ASC"
    return {
        "added": f"p.added_at {d}, p.rowid {d}",
        "published": f"(p.published_date IS NULL), p.published_date {d}, p.added_at {d}",
        "priority": f"p.priority {d}, p.added_at DESC",
        "status_changed": f"p.status_changed_at {d}, p.rowid {d}",
        "title": f"p.title COLLATE NOCASE {d}",
    }.get(sort, f"p.added_at {d}, p.rowid {d}")


def _sort_key(sort: str, s: PaperSummary) -> Any:
    if sort == "published":
        return s.published_date or ""
    if sort == "priority":
        return (s.priority, s.added_at)
    if sort == "status_changed":
        return s.status_changed_at
    if sort == "title":
        return s.title.lower()
    return s.added_at


def _hits(ids: list[str], scores: dict[str, float] | None = None, snippets: dict[str, str | None] | None = None
          ) -> list[SearchHit]:
    summaries = papers.get_summaries(ids)
    out = []
    for pid in ids:
        s = summaries.get(pid)
        if s is None:
            continue
        out.append(SearchHit(
            **s.model_dump(),
            score=(scores or {}).get(pid),
            snippet=render_snippet((snippets or {}).get(pid)),
        ))
    return out


# ------------------------------------------------------------------------------------------------
# Candidate generators
# ------------------------------------------------------------------------------------------------
def _fts_candidates(match: str, where: str, params: list[Any], limit: int) -> list[tuple[str, float, str]]:
    """Top FTS matches among filtered rows: [(id, bm25 (lower is better), raw snippet)]."""
    try:
        rows = db.conn().execute(
            f"SELECT p.id, {_BM25} AS bm, {_SNIPPET} AS snip FROM papers_fts "
            f"JOIN papers p ON p.rowid = papers_fts.rowid WHERE papers_fts MATCH ? AND {where} "
            "ORDER BY bm LIMIT ?",
            [match, *params, limit],
        ).fetchall()
    except sqlite3.OperationalError as e:
        log.warning("FTS query %r failed: %s", match, e)
        return []
    return [(r["id"], float(r["bm"]), r["snip"]) for r in rows]


def _filtered_ids(where: str, params: list[Any]) -> list[str]:
    return [r["id"] for r in db.conn().execute(f"SELECT p.id FROM papers p WHERE {where}", params)]


def match_cutoff(library_sims: np.ndarray, best: float) -> float:
    """The similarity a paper needs to count as a semantic match for this query.

    `library_sims` are the query's similarities to every paper with a vector (the reference for what is
    typical), `best` is the best one among the papers being searched. See embeddings.MatchCutoff.
    """
    cut = embeddings.match_cutoff()
    threshold = cut.floor
    if cut.margin is not None:
        threshold = max(threshold, best - cut.margin)
    if cut.above_median is not None and library_sims.size >= cut.min_reference:
        typical = float(np.median(library_sims)) + cut.above_median
        threshold = max(threshold, typical if cut.median_cap is None else min(typical, cut.median_cap))
    return threshold


def _semantic_candidates(q: str, where: str, params: list[Any], limit: int) -> tuple[list[tuple[str, float]], float]:
    """Top cosine neighbours among filtered rows that have vectors, best first: ([(id, similarity)], cutoff).

    Only candidates with similarity >= cutoff are semantic matches (match_cutoff); the others still
    carry rank information for papers that match by keyword.
    """
    all_ids, matrix = embeddings.vectors()
    allowed = set(_filtered_ids(where, params))
    rows = [i for i, pid in enumerate(all_ids) if pid in allowed]
    if not rows:
        return [], float("inf")
    qv = embeddings.embed_query(q)
    if qv.shape[0] != matrix.shape[1]:
        log.warning("query/vector dimension mismatch (%s vs %s)", qv.shape, matrix.shape)
        return [], float("inf")
    library_sims = matrix @ qv
    sims = library_sims[rows]
    top = np.argsort(-sims, kind="stable")[:limit]
    cutoff = match_cutoff(library_sims, float(sims[top[0]]))
    return [(all_ids[rows[i]], float(sims[i])) for i in top], cutoff


# ------------------------------------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------------------------------------
def search_papers(
    q: str | None,
    *,
    status: list[str] | None = None,
    folder: str | None = None,
    tag: str | None = None,
    source: str | None = None,
    mode: SearchMode = "hybrid",
    sort: str = "relevance",
    limit: int = 50,
    offset: int = 0,
    order: str | None = None,
    project: int | None = None,
) -> PaperList:
    """Search / list papers. `status` None → all but inbox & archived; ["all"] → no status filter.

    `project` restricts to members of that research project. `order` (asc|desc) defaults to desc,
    except asc for sort=title.
    """
    limit = max(0, min(int(limit), 200))
    offset = max(0, int(offset))
    sort = sort if sort in SORTS else "relevance"
    desc = (order or ("asc" if sort == "title" else "desc")).lower() != "asc"
    where, params = _filters(status, folder, tag, source, project)
    q = (q or "").strip()

    if not q:
        c = db.conn()
        total = c.execute(f"SELECT count(*) FROM papers p WHERE {where}", params).fetchone()[0]
        ids = [r["id"] for r in c.execute(
            f"SELECT p.id FROM papers p WHERE {where} ORDER BY {_order_sql(sort, desc)} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )]
        return PaperList(items=_hits(ids), total=total)

    match = fts_query(q)
    if mode != "keyword" and not embeddings.available():
        mode = "keyword"
    if mode == "keyword":
        return _keyword_search(match, where, params, sort, desc, limit, offset)

    fts = _fts_candidates(match, where, params, CANDIDATES) if (match and mode == "hybrid") else []
    try:
        sem, cutoff = _semantic_candidates(q, where, params, CANDIDATES)
    except embeddings.EmbeddingsUnavailable:
        return _keyword_search(match, where, params, sort, desc, limit, offset)
    scores: dict[str, float] = {}
    if mode == "semantic":
        scores = {pid: sim for pid, sim in sem if sim >= cutoff}
    else:
        # Results: keyword matches plus semantic matches. Every candidate's semantic rank still feeds
        # RRF, so keyword matches are ordered by meaning too, but near-misses never join the results.
        members = {pid for pid, _, _ in fts} | {pid for pid, sim in sem if sim >= cutoff}
        for rank, (pid, _, _) in enumerate(fts, start=1):
            scores[pid] = scores.get(pid, 0.0) + 1.0 / (RRF_K + rank)
        for rank, (pid, _) in enumerate(sem, start=1):
            if pid in members:
                scores[pid] = scores.get(pid, 0.0) + 1.0 / (RRF_K + rank)
    snippets: dict[str, str | None] = {pid: snip for pid, _, snip in fts}
    ranked = sorted(scores, key=lambda pid: scores[pid], reverse=desc)
    if sort != "relevance":
        summaries = papers.get_summaries(ranked)
        ranked = [pid for pid in ranked if pid in summaries]
        if sort == "published":  # undated papers last in either direction
            dated = [p for p in ranked if summaries[p].published_date]
            undated = [p for p in ranked if not summaries[p].published_date]
            ranked = sorted(dated, key=lambda p: _sort_key(sort, summaries[p]), reverse=desc) + undated
        else:
            ranked = sorted(ranked, key=lambda p: _sort_key(sort, summaries[p]), reverse=desc)
    page = ranked[offset:offset + limit]
    return PaperList(items=_hits(page, {p: scores[p] for p in page}, snippets), total=len(ranked))


def _keyword_search(
    match: str | None, where: str, params: list[Any], sort: str, desc: bool, limit: int, offset: int
) -> PaperList:
    if not match:
        return PaperList(items=[], total=0)
    c = db.conn()
    base = (
        "FROM papers_fts JOIN papers p ON p.rowid = papers_fts.rowid "
        f"WHERE papers_fts MATCH ? AND {where}"
    )
    order = (f"bm {'ASC' if desc else 'DESC'}" if sort == "relevance" else _order_sql(sort, desc))
    try:
        total = c.execute(f"SELECT count(*) {base}", [match, *params]).fetchone()[0]
        rows = c.execute(
            f"SELECT p.id, {_BM25} AS bm, {_SNIPPET} AS snip {base} ORDER BY {order} LIMIT ? OFFSET ?",
            [match, *params, limit, offset],
        ).fetchall()
    except sqlite3.OperationalError as e:
        log.warning("FTS query %r failed: %s", match, e)
        return PaperList(items=[], total=0)
    ids = [r["id"] for r in rows]
    return PaperList(
        items=_hits(ids, {r["id"]: -float(r["bm"]) for r in rows}, {r["id"]: r["snip"] for r in rows}),
        total=total,
    )


# ------------------------------------------------------------------------------------------------
# Profile ranking (daily brief backlog picks)
# ------------------------------------------------------------------------------------------------
def _terms(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9][a-z0-9\-]+", text.lower()) if w not in _STOPWORDS}


def _bonus(priority: int, added_at: str | None, now: datetime) -> float:
    """Small nudges: +0.02 per priority level, up to +0.03 for papers added in the last 14 days."""
    b = 0.02 * max(0, min(3, priority or 0))
    added = db.parse_iso(added_at)
    if added is not None:
        age_days = (now - added).total_seconds() / 86400
        if 0 <= age_days < 14:
            b += 0.03 * (1 - age_days / 14)
    return b


def rank_by_profile(
    profile: list[tuple[str, float]],
    *,
    statuses: Iterable[str] = ("to_read",),
    limit: int = 40,
    exclude: set[str] | frozenset[str] = frozenset(),
) -> list[tuple[str, float]]:
    """Papers (with the given statuses) ranked by weighted similarity to (text, weight) profile entries.

    Score = weighted mean of cosine similarities (profile texts embedded with the query model) plus
    small priority / recently-added bonuses. Falls back to keyword overlap without embeddings.
    Returns [(paper_id, score)] best first.
    """
    entries = [(t.strip(), float(w)) for t, w in profile if t and t.strip() and w > 0]
    sts = list(statuses)
    if not sts:
        return []
    rows = db.conn().execute(
        f"SELECT id, title, abstract, tags, priority, added_at FROM papers WHERE status IN ({','.join('?' * len(sts))})",
        sts,
    ).fetchall()
    rows = [r for r in rows if r["id"] not in exclude]
    if not rows:
        return []
    now = datetime.now(UTC)
    base: dict[str, float] = {r["id"]: 0.0 for r in rows}
    if entries:
        weights = np.array([w for _, w in entries], dtype=np.float32)
        done = False
        if embeddings.available():
            try:
                embeddings.ensure_paper_embeddings([r["id"] for r in rows], allow_download=False)
                ids, matrix = embeddings.vectors([r["id"] for r in rows])
                if ids:
                    prof = embeddings.embed_queries([t for t, _ in entries])
                    sims = matrix @ prof.T                    # (papers, entries)
                    scores = sims @ weights / float(weights.sum())
                    for pid, s in zip(ids, scores, strict=True):
                        base[pid] = float(s)
                done = True
            except embeddings.EmbeddingsUnavailable:
                done = False
        if not done:
            entry_terms = [(_terms(t), w) for t, w in entries]
            for r in rows:
                title_terms = _terms(r["title"] or "")
                body_terms = _terms(f"{r['abstract'] or ''} {' '.join(db.loads(r['tags'], []) or [])}")
                total = 0.0
                for terms, w in entry_terms:
                    if not terms:
                        continue
                    hit = sum(1.0 if t in title_terms else 0.5 if t in body_terms else 0.0 for t in terms)
                    total += w * hit / len(terms)
                base[r["id"]] = total / float(weights.sum())
    scored = [(r["id"], round(base[r["id"]] + _bonus(r["priority"], r["added_at"], now), 6)) for r in rows]
    scored.sort(key=lambda x: (-x[1], x[0]))
    return scored[: max(0, limit)]
