"""Passages: chunks of paper full texts and of documents, with keyword + semantic passage search.

A paper's full text (fulltext.py) arrives as one string per PDF page; a document's body as one string.
Text is split into chunks of about CHUNK_CHARS on paragraph, then sentence boundaries. Chunks never span
two pages, so every passage carries its page number and a page reassembles exactly from its chunks.

Search fuses FTS5 BM25 over `chunks_fts` and cosine similarity over chunk vectors with reciprocal-rank
fusion, like search.search_papers: results are the keyword matches plus semantic matches that clear
search.match_cutoff. Vectors are computed by the `passages_embed` job (chained by whatever writes
chunks) and held in memory, reloaded when the set of embedded chunks changes (another process included).
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

import numpy as np

from . import db, embeddings, jobs, search
from .models import Passage, PassageList

log = logging.getLogger(__name__)

CHUNK_CHARS = 1400
MIN_CHUNK_CHARS = 250          # a shorter tail joins the previous chunk on the same page
EMBED_BATCH = 16               # small batches: embeddings.wait_until_cool checks the CPU between them
# The passages_embed job also rests as long as each batch took (0.5 duty cycle): a backlog of thousands of
# passages must not keep the CPU busy for an hour (see embeddings.EMBED_THREADS / wait_until_cool).
EMBED_REST_RATIO = 1.0
_sleep = time.sleep
CANDIDATES = 200
RRF_K = 60
_SNIPPET = f"snippet(chunks_fts, 0, '{search._MARK_OPEN}', '{search._MARK_CLOSE}', '…', 28)"

_cache_lock = threading.Lock()
_cache: tuple[tuple[int, int, int], np.ndarray, np.ndarray] | None = None   # (signature, ids, matrix)


# ------------------------------------------------------------------------------------------------
# Chunking
# ------------------------------------------------------------------------------------------------
def _clean(text: str) -> str:
    """PDF/plain text → paragraphs separated by blank lines, lines inside a paragraph joined."""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("­", "")
    text = re.sub(r"(\w)-\n(?=[a-z])", r"\1", text)           # hyphenated line breaks
    paras = re.split(r"\n\s*\n", text)
    out = []
    for p in paras:
        p = re.sub(r"[ \t]*\n[ \t]*", " ", p.strip())
        p = re.sub(r"[ \t]{2,}", " ", p)
        if p:
            out.append(p)
    return "\n\n".join(out)


def _sentences(par: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9(\[])", par)
    out: list[str] = []
    for s in parts:
        while len(s) > CHUNK_CHARS:            # no sentence boundary at all: hard split on a space
            cut = s.rfind(" ", 0, CHUNK_CHARS)
            cut = cut if cut > CHUNK_CHARS // 2 else CHUNK_CHARS
            out.append(s[:cut].strip())
            s = s[cut:].strip()
        if s:
            out.append(s)
    return out


def _split(text: str) -> list[str]:
    chunks: list[str] = []
    cur = ""
    for par in _clean(text).split("\n\n"):
        pieces = [par] if len(par) <= CHUNK_CHARS else _sentences(par)
        for piece in pieces:
            sep = "\n\n" if piece is par else " "
            if cur and len(cur) + len(sep) + len(piece) > CHUNK_CHARS:
                chunks.append(cur)
                cur = piece
            else:
                cur = f"{cur}{sep}{piece}" if cur else piece
    if cur:
        if chunks and len(cur) < MIN_CHUNK_CHARS and len(chunks[-1]) + len(cur) <= CHUNK_CHARS + MIN_CHUNK_CHARS:
            chunks[-1] = f"{chunks[-1]}\n\n{cur}"
        else:
            chunks.append(cur)
    return chunks


def chunk_pages(pages: list[str]) -> list[tuple[int | None, str]]:
    """(1-based page, chunk text) for PDF pages; a single-element list counts as one unpaged text."""
    if len(pages) == 1:
        return [(None, c) for c in _split(pages[0])]
    return [(i, c) for i, page in enumerate(pages, start=1) for c in _split(page)]


# ------------------------------------------------------------------------------------------------
# Writes
# ------------------------------------------------------------------------------------------------
def _insert(c: sqlite3.Connection, owner: str, owner_id: Any, rows: list[tuple[int | None, str]]) -> int:
    c.executemany(
        f"INSERT INTO chunks({owner}, seq, page, text) VALUES (?, ?, ?, ?)",
        [(owner_id, seq, page, text) for seq, (page, text) in enumerate(rows)],
    )
    return len(rows)


def replace_paper_chunks(paper_id: str, pages: list[str]) -> int:
    """Replace a paper's passages with these PDF page texts (page i+1 = pages[i]). Returns the chunk count."""
    rows = [(i, c) for i, page in enumerate(pages, start=1) for c in _split(page)]
    with db.transaction() as c:
        c.execute("DELETE FROM chunks WHERE paper_id = ?", (paper_id,))
        n = _insert(c, "paper_id", paper_id, rows)
    return n


def replace_document_chunks(document_id: int, text: str) -> int:
    """Replace a document's passages with chunks of `text`. Returns the chunk count."""
    rows = [(None, c) for c in _split(text)]
    with db.transaction() as c:
        c.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))
        n = _insert(c, "document_id", document_id, rows)
    return n


def delete_chunks(*, paper_id: str | None = None, document_id: int | None = None) -> None:
    if paper_id is not None:
        db.conn().execute("DELETE FROM chunks WHERE paper_id = ?", (paper_id,))
    if document_id is not None:
        db.conn().execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))


def submit_embed() -> None:
    """Queue `passages_embed` (deduplicated). Never raises."""
    try:
        jobs.submit("passages_embed", trigger="chain")
    except Exception as e:  # noqa: BLE001 - indexing must not fail the caller's write
        log.warning("could not submit passages_embed: %s", e)


# ------------------------------------------------------------------------------------------------
# Reads
# ------------------------------------------------------------------------------------------------
def paper_page_count(paper_id: str) -> int:
    row = db.conn().execute("SELECT max(page) FROM chunks WHERE paper_id = ?", (paper_id,)).fetchone()
    return int(row[0] or 0)


def paper_pages(paper_id: str, first: int = 1, last: int | None = None) -> list[tuple[int, str]]:
    """[(page, text)] for pages first..last (inclusive) that have text, reassembled from the chunks."""
    rows = db.conn().execute(
        "SELECT page, text FROM chunks WHERE paper_id = ? AND page >= ? AND page <= ? ORDER BY seq",
        (paper_id, first, last if last is not None else 1_000_000),
    ).fetchall()
    pages: dict[int, list[str]] = {}
    for r in rows:
        pages.setdefault(int(r["page"]), []).append(r["text"])
    return [(p, "\n\n".join(texts)) for p, texts in sorted(pages.items())]


def chunk_counts() -> tuple[int, int]:
    """(chunks, chunks with a vector)."""
    row = db.conn().execute("SELECT count(*), count(vector) FROM chunks").fetchone()
    return int(row[0]), int(row[1])


# ------------------------------------------------------------------------------------------------
# Vectors
# ------------------------------------------------------------------------------------------------
def embed_pending(limit: int | None = None, progress: Callable[[str], None] | None = None, *,
                  rest_ratio: float = 0.0) -> int:
    """Compute vectors for chunks that have none (oldest first). Returns how many were embedded.

    rest_ratio: after each batch, pause rest_ratio × the batch's time (keeps long runs from heating the CPU).
    """
    c = db.conn()
    done = 0
    total = c.execute("SELECT count(*) FROM chunks WHERE vector IS NULL").fetchone()[0]
    if limit is not None:
        total = min(total, limit)
    while limit is None or done < limit:
        batch = EMBED_BATCH if limit is None else min(EMBED_BATCH, limit - done)
        rows = c.execute("SELECT id, text FROM chunks WHERE vector IS NULL ORDER BY id LIMIT ?", (batch,)).fetchall()
        if not rows:
            break
        started = time.monotonic()
        vecs = embeddings.embed_texts([r["text"] for r in rows]).astype("<f4")
        with db.transaction() as tx:
            tx.executemany("UPDATE chunks SET vector = ? WHERE id = ?",
                           [(vecs[i].tobytes(), r["id"]) for i, r in enumerate(rows)])
        done += len(rows)
        if progress and (done % (EMBED_BATCH * 40) < len(rows) or done >= total):
            progress(f"embedded {done}/{total} passages")
        if rest_ratio > 0 and len(rows) == batch:          # more may follow
            _sleep(min(30.0, (time.monotonic() - started) * rest_ratio))
    return done


def _signature(c: sqlite3.Connection) -> tuple[int, int, int]:
    row = c.execute(
        "SELECT count(*), coalesce(max(id), 0), coalesce(sum(id), 0) FROM chunks WHERE vector IS NOT NULL"
    ).fetchone()
    return int(row[0]), int(row[1]), int(row[2])


def _vectors() -> tuple[np.ndarray, np.ndarray]:
    """(chunk ids, matrix) of every embedded chunk, cached until the embedded set changes."""
    global _cache
    c = db.conn()
    sig = _signature(c)
    with _cache_lock:
        if _cache is not None and _cache[0] == sig:
            return _cache[1], _cache[2]
    ids: list[int] = []
    vecs: list[np.ndarray] = []
    dim: int | None = None
    for r in c.execute("SELECT id, vector FROM chunks WHERE vector IS NOT NULL ORDER BY id"):
        v = np.frombuffer(r["vector"], dtype="<f4")
        if dim is None:
            dim = v.shape[0]
        if v.shape[0] != dim:
            continue
        ids.append(int(r["id"]))
        vecs.append(v)
    id_arr = np.array(ids, dtype=np.int64)
    matrix = np.vstack(vecs) if vecs else np.zeros((0, dim or embeddings.MODEL_DIM), dtype=np.float32)
    with _cache_lock:
        _cache = (sig, id_arr, matrix)
    return id_arr, matrix


def reset_cache() -> None:
    global _cache
    with _cache_lock:
        _cache = None


# ------------------------------------------------------------------------------------------------
# Search
# ------------------------------------------------------------------------------------------------
def _filters(
    paper_id: str | None, document_id: int | None, project_id: int | None, kind: str | None
) -> tuple[str, list[Any]]:
    where = ["1"]
    params: list[Any] = []
    if paper_id is not None:
        where.append("c.paper_id = ?")
        params.append(paper_id)
    if document_id is not None:
        where.append("c.document_id = ?")
        params.append(document_id)
    if kind == "paper":
        where.append("c.paper_id IS NOT NULL")
    elif kind == "document":
        where.append("c.document_id IS NOT NULL")
    if project_id is not None:
        where.append(
            "(c.paper_id IN (SELECT paper_id FROM project_papers WHERE project_id = ?) "
            "OR c.document_id IN (SELECT id FROM documents WHERE project_id = ?))"
        )
        params += [project_id, project_id]
    return " AND ".join(where), params


def _fts(match: str, where: str, params: list[Any], limit: int) -> list[tuple[int, float, str | None]]:
    try:
        rows = db.conn().execute(
            f"SELECT c.id, bm25(chunks_fts) AS bm, {_SNIPPET} AS snip FROM chunks_fts "
            f"JOIN chunks c ON c.id = chunks_fts.rowid WHERE chunks_fts MATCH ? AND {where} ORDER BY bm LIMIT ?",
            [match, *params, limit],
        ).fetchall()
    except sqlite3.OperationalError as e:
        log.warning("passage FTS query %r failed: %s", match, e)
        return []
    return [(int(r["id"]), float(r["bm"]), r["snip"]) for r in rows]


def _semantic(q: str, where: str, params: list[Any], filtered: bool, limit: int) -> tuple[list[tuple[int, float]], float]:
    ids, matrix = _vectors()
    if ids.size == 0:
        return [], float("inf")
    qv = embeddings.embed_query(q)
    if qv.shape[0] != matrix.shape[1]:
        log.warning("query/passage vector dimension mismatch (%s vs %s)", qv.shape, matrix.shape)
        return [], float("inf")
    all_sims = matrix @ qv
    if filtered:
        allowed = {int(r[0]) for r in db.conn().execute(f"SELECT c.id FROM chunks c WHERE {where}", params)}
        rows = np.array([i for i, cid in enumerate(ids.tolist()) if cid in allowed], dtype=np.int64)
    else:
        rows = np.arange(ids.size)
    if rows.size == 0:
        return [], float("inf")
    sims = all_sims[rows]
    top = np.argsort(-sims, kind="stable")[:limit]
    cutoff = search.match_cutoff(all_sims, float(sims[top[0]]))
    return [(int(ids[rows[i]]), float(sims[i])) for i in top], cutoff


def search_chunks(
    q: str,
    *,
    paper_id: str | None = None,
    document_id: int | None = None,
    project_id: int | None = None,
    kind: str | None = None,
    mode: str = "hybrid",
    limit: int = 10,
    offset: int = 0,
) -> tuple[list[tuple[int, float, str | None]], int]:
    """([(chunk id, score, raw snippet)], total) for a passage query, best first."""
    q = (q or "").strip()
    if not q:
        return [], 0
    where, params = _filters(paper_id, document_id, project_id, kind)
    filtered = len(params) > 0 or kind is not None
    match = search.fts_query(q)
    if mode != "keyword" and not embeddings.available():
        mode = "keyword"
    fts = _fts(match, where, params, CANDIDATES) if (match and mode != "semantic") else []
    sem: list[tuple[int, float]] = []
    cutoff = float("inf")
    if mode != "keyword":
        try:
            sem, cutoff = _semantic(q, where, params, filtered, CANDIDATES)
        except embeddings.EmbeddingsUnavailable:
            sem = []
    snippets = {cid: snip for cid, _, snip in fts}
    scores: dict[int, float] = {}
    if mode == "keyword" or not sem:
        for rank, (cid, _, _) in enumerate(fts, start=1):
            scores[cid] = 1.0 / (RRF_K + rank)
    elif mode == "semantic":
        scores = {cid: sim for cid, sim in sem if sim >= cutoff}
    else:
        members = {cid for cid, _, _ in fts} | {cid for cid, sim in sem if sim >= cutoff}
        for rank, (cid, _, _) in enumerate(fts, start=1):
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + rank)
        for rank, (cid, _) in enumerate(sem, start=1):
            if cid in members:
                scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + rank)
    ranked = sorted(scores, key=lambda cid: (-scores[cid], cid))
    page = ranked[offset:offset + limit]
    return [(cid, scores[cid], snippets.get(cid)) for cid in page], len(ranked)


def passages(hits: Iterable[tuple[int, float, str | None]]) -> list[Passage]:
    """Passage models (with their paper / document summaries) for search hits, in the given order."""
    from . import documents, papers

    hits = list(hits)
    if not hits:
        return []
    ids = [cid for cid, _, _ in hits]
    rows = {
        int(r["id"]): r
        for r in db.conn().execute(
            f"SELECT id, paper_id, document_id, page, text FROM chunks WHERE id IN ({','.join('?' * len(ids))})", ids
        )
    }
    paper_summaries = papers.get_summaries([r["paper_id"] for r in rows.values() if r["paper_id"]])
    doc_summaries = documents.get_summaries([r["document_id"] for r in rows.values() if r["document_id"]])
    out = []
    for cid, score, snip in hits:
        r = rows.get(cid)
        if r is None:
            continue
        out.append(Passage(
            chunk_id=cid,
            paper=paper_summaries.get(r["paper_id"]) if r["paper_id"] else None,
            document=doc_summaries.get(r["document_id"]) if r["document_id"] else None,
            page=r["page"],
            text=r["text"],
            snippet=search.render_snippet(snip),
            score=round(score, 5),
        ))
    return out


def search_passages(q: str, **kw: Any) -> PassageList:
    hits, total = search_chunks(q, **kw)
    return PassageList(items=passages(hits), total=total)


# ------------------------------------------------------------------------------------------------
# Job
# ------------------------------------------------------------------------------------------------
@jobs.job("passages_embed", "Compute semantic vectors for paper full-text and document passages")
def run_embed(ctx: jobs.JobContext) -> dict[str, Any]:
    if not db.get_settings().semantic_search:
        ctx.progress("semantic search is turned off in settings; nothing to do")
        return {"embedded": 0, "skipped": "semantic search disabled"}
    if not embeddings.available(allow_download=True):
        reason = embeddings.last_error() or "embedding model unavailable"
        raise RuntimeError(f"embedding model unavailable: {reason}")
    n = embed_pending(progress=ctx.progress, rest_ratio=EMBED_REST_RATIO)
    chunks, embedded = chunk_counts()
    ctx.progress(f"done: embedded {n} passages ({embedded}/{chunks} have vectors)")
    return {"embedded": n, "chunks": chunks, "with_vectors": embedded}
