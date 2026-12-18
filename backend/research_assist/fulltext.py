"""Paper full text (docs/SOURCES.md "fulltext.py"): download a paper's PDF, extract per-page text, index it
as passages.

* Sources, tried in order: arXiv (``https://arxiv.org/pdf/<id>`` for papers with an arXiv id), then the PDF
  stored in Zotero (an ``imported_file``/``imported_url`` PDF attachment of the paper's Zotero item, via
  ``GET /users/<uid>/items/<key>/file``; only while Zotero is connected). arXiv downloads share arxiv.py's
  throttle (one request at a time, >= 3 s apart, its User-Agent), so they never crowd the metadata API.
* Extraction: the PDF goes to a temp file under ``<data>/tmp`` and ``pdftotext -enc UTF-8 <pdf> -`` turns
  it into text, one page per form feed. PDFs are never kept. The pages become chunks
  (passages.replace_paper_chunks, so every passage carries its page number) and a ``paper_texts`` row.
* Outcomes (``paper_texts.status``): ``ready``; ``unavailable`` (no source, HTTP 404, not a PDF, a scanned
  PDF without text) is final; ``failed`` (network, server or extraction errors) is retried by later runs
  until MAX_ATTEMPTS consecutive failures. ``unavailable`` rows written because the paper had no source at
  all (``source`` NULL) are retried once the paper gains one (a PDF attached in Zotero, say). A refetch
  that fails keeps an already indexed text and only notes the error. "Fetch now" (fetch_one) ignores the
  retry cap.
* Job ``fulltext`` (args ``{paper_ids?: [...], force?: bool, include_sample?: bool}``): requested ids first
  (any paper status, all of them with force), then library papers (not inbox) that have a source and are
  due, never-tried before retries, oldest-added first. The sample library's papers (demo.py) are left out of
  that sweep unless include_sample is set, which a run started by hand sets (POST /api/jobs/fulltext:
  Settings → Full text → Fetch missing full texts), so nothing is downloaded for papers the user didn't add
  until they ask. One paper's error never stops the run. A run takes at most RUN_LIMIT
  papers and chains a follow-up run for the rest, so a large backlog is indexed in slices (and searchable
  after each one: every run that indexed something chains ``passages_embed``). After ARXIV_DOWN_AFTER
  consecutive arXiv outages a run stops asking arXiv; those papers stay due for the next run.
  Papers whose only source can't be tried now (Zotero disconnected) are left untouched by the job.

Tests mock HTTP with respx and replace ``arxiv._sleep``; extraction tests need a real ``pdftotext``.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from . import arxiv, config, db, jobs, passages
from .models import FullTextStatus, PageText, PaperTextInfo, PaperTextPages

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3                       # consecutive failures before the job stops retrying a paper
RUN_LIMIT = 200                        # papers per job run; the rest go to a chained follow-up run
ARXIV_DOWN_AFTER = 3                   # consecutive arXiv outages before a run stops asking arXiv
PDF_TIMEOUT = httpx.Timeout(60.0, connect=15.0)
MAX_PDF_BYTES = 100 * 2**20
PDFTOTEXT_TIMEOUT_S = 120
MIN_CHARS_PER_PAGE = 20                # less text than this per page on average: a scanned PDF
PDF_LINK_MODES = ("imported_file", "imported_url")

PDFTOTEXT_MISSING = "pdftotext is not installed on the server (install poppler-utils / poppler)"
NO_TEXT = "no extractable text (scanned PDF?)"
NO_SOURCE = "no PDF source: not an arXiv paper and no PDF stored in Zotero"

_ZOTERO_PDF = (
    "SELECT za.key FROM zotero_items zi JOIN zotero_attachments za ON za.parent_key = zi.item_key "
    "WHERE zi.paper_id = {paper} AND za.content_type = 'application/pdf' "
    f"AND za.link_mode IN {PDF_LINK_MODES!r}"
)
# SQL over `papers p` (LEFT JOIN paper_texts t): the paper has a PDF source / is due for a try.
_HAS_SOURCE = f"(coalesce(p.arxiv_id, '') != '' OR EXISTS ({_ZOTERO_PDF.format(paper='p.id')}))"
_DUE = (
    f"(t.paper_id IS NULL OR (t.status = 'failed' AND t.attempts < {MAX_ATTEMPTS}) "
    f"OR (t.status = 'unavailable' AND t.source IS NULL AND {_HAS_SOURCE}))"
)
_SELECT = (
    "SELECT p.id, p.added_at, t.paper_id IS NOT NULL AS tried FROM papers p "
    "LEFT JOIN paper_texts t ON t.paper_id = p.id WHERE "
)


class FetchError(RuntimeError):
    """A try failed in a way worth retrying (network, server, extraction)."""


class ArxivDown(FetchError):
    """arXiv itself is not answering (timeouts, connection errors, HTTP 429/5xx)."""


class Unavailable(RuntimeError):
    """The source has no usable PDF (missing, not a PDF, no text); retrying won't help."""


@dataclass
class _Run:
    """State of one job run (or one fetch_one call)."""

    defer: bool = True                 # job: leave papers whose source can't be tried now for a later run
    arxiv_outages: int = 0             # consecutive arXiv outages
    deferred: str = ""                 # why the last paper was deferred

    @property
    def arxiv_ok(self) -> bool:
        return self.arxiv_outages < ARXIV_DOWN_AFTER


# ------------------------------------------------------------------------------------------------
# Downloads
# ------------------------------------------------------------------------------------------------
@contextmanager
def _arxiv_slot() -> Iterator[None]:
    """Hold arxiv.py's throttle for one request, >= arxiv.MIN_INTERVAL_S after the previous one ended."""
    with arxiv._throttle:
        wait = arxiv._last_request_at + arxiv.MIN_INTERVAL_S - time.monotonic()
        if wait > 0:
            arxiv._sleep(wait)
        try:
            yield
        finally:
            arxiv._last_request_at = time.monotonic()


def _read_capped(r: httpx.Response) -> bytes:
    body = bytearray()
    for part in r.iter_bytes():
        body += part
        if len(body) > MAX_PDF_BYTES:
            raise Unavailable(f"the PDF is larger than {MAX_PDF_BYTES // 2**20} MB")
    return bytes(body)


def _download_arxiv(arxiv_id: str) -> bytes:
    url = arxiv.pdf_url(arxiv_id)
    with _arxiv_slot():
        try:
            with httpx.stream(
                "GET", url, headers={"User-Agent": arxiv.USER_AGENT}, timeout=PDF_TIMEOUT, follow_redirects=True,
            ) as r:
                code = r.status_code
                if code in (404, 410):
                    raise Unavailable(f"arXiv has no PDF for {arxiv_id} (HTTP {code})")
                if code == 429 or code >= 500:
                    raise ArxivDown(f"arXiv returned HTTP {code} for the PDF")
                if code != 200:
                    raise FetchError(f"arXiv returned HTTP {code} for the PDF")
                return _read_capped(r)
        except httpx.TimeoutException:
            raise ArxivDown("the arXiv PDF download timed out") from None
        except httpx.TransportError as e:
            raise ArxivDown(f"could not reach arXiv ({type(e).__name__})") from None
        except httpx.HTTPError as e:
            raise FetchError(f"arXiv PDF download failed ({type(e).__name__})") from None


def _arxiv_source(arxiv_id: str, run: _Run) -> Callable[[], bytes]:
    def download() -> bytes:
        try:
            data = _download_arxiv(arxiv_id)
        except ArxivDown:
            run.arxiv_outages += 1
            raise
        except Unavailable:
            run.arxiv_outages = 0
            raise
        run.arxiv_outages = 0
        return data

    return download


def _zotero_pdf_key(paper_id: str) -> str | None:
    """Key of the paper's stored Zotero PDF (the oldest one when there are several)."""
    row = db.conn().execute(_ZOTERO_PDF.format(paper="?") + " ORDER BY za.version, za.key LIMIT 1", (paper_id,)).fetchone()
    return row[0] if row else None


def _zotero_connected() -> bool:
    from . import zotero  # lazy: zotero.py may chain this module's job

    return zotero.is_connected()


def _download_zotero(attachment_key: str) -> bytes:
    from . import zotero

    try:
        with zotero._client() as client:
            return client.download_file(attachment_key, max_bytes=MAX_PDF_BYTES)
    except zotero.ZoteroNotFound:
        raise Unavailable("Zotero has no stored file for the PDF attachment") from None
    except zotero.ZoteroError as e:
        raise FetchError(str(e)) from None


# ------------------------------------------------------------------------------------------------
# Extraction
# ------------------------------------------------------------------------------------------------
def _pdftotext() -> str | None:
    return shutil.which("pdftotext")


def pdftotext_available() -> bool:
    return _pdftotext() is not None


def extract_pages(pdf: bytes) -> list[str]:
    """Per-page text of a PDF (pdftotext). Raises Unavailable (not a PDF, no text) or FetchError."""
    if b"%PDF-" not in pdf[:1024]:
        raise Unavailable("the download is not a PDF")
    exe = _pdftotext()
    if exe is None:
        raise FetchError(PDFTOTEXT_MISSING)
    tmp_dir = config.get_config().data_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="fulltext-", suffix=".pdf", dir=tmp_dir)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pdf)
        proc = subprocess.run(
            [exe, "-enc", "UTF-8", name, "-"], capture_output=True, timeout=PDFTOTEXT_TIMEOUT_S, check=False,
        )
    except subprocess.TimeoutExpired:
        raise FetchError(f"pdftotext took longer than {PDFTOTEXT_TIMEOUT_S} s") from None
    finally:
        Path(name).unlink(missing_ok=True)
    if proc.returncode != 0:
        detail = " ".join(proc.stderr.decode("utf-8", "replace").split())[:300]
        raise FetchError(f"pdftotext failed (exit {proc.returncode})" + (f": {detail}" if detail else ""))
    pages = proc.stdout.decode("utf-8", "replace").replace("\x00", "").split("\f")
    if pages and not pages[-1].strip():
        pages.pop()  # pdftotext ends every page with a form feed
    if not pages or sum(len(p.strip()) for p in pages) < MIN_CHARS_PER_PAGE * len(pages):
        raise Unavailable(NO_TEXT)
    return pages


# ------------------------------------------------------------------------------------------------
# paper_texts rows
# ------------------------------------------------------------------------------------------------
def _info(row: sqlite3.Row) -> PaperTextInfo:
    return PaperTextInfo(
        status=row["status"], source=row["source"], pages=row["pages"], chars=row["chars"],
        error=row["error"], fetched_at=row["fetched_at"],
    )


def text_info(paper_id: str) -> PaperTextInfo | None:
    row = db.conn().execute("SELECT * FROM paper_texts WHERE paper_id = ?", (paper_id,)).fetchone()
    return _info(row) if row else None


def _upsert(paper_id: str, status: str, source: str | None, *, pages: int | None = None,
            chars: int | None = None, error: str | None = None) -> None:
    """Write the outcome of a try; attempts counts consecutive tries with the same outcome."""
    db.conn().execute(
        "INSERT INTO paper_texts(paper_id, status, source, pages, chars, error, attempts, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 1, ?) ON CONFLICT(paper_id) DO UPDATE SET status = excluded.status, "
        "source = excluded.source, pages = excluded.pages, chars = excluded.chars, error = excluded.error, "
        "attempts = CASE WHEN paper_texts.status = excluded.status THEN paper_texts.attempts + 1 ELSE 1 END, "
        "fetched_at = excluded.fetched_at",
        (paper_id, status, source, pages, chars, error, db.now_iso()),
    )


def _store(paper_id: str, source: str, pages: list[str]) -> PaperTextInfo:
    with db.transaction():
        n = passages.replace_paper_chunks(paper_id, pages)
        _upsert(paper_id, "ready", source, pages=len(pages), chars=sum(len(p) for p in pages))
    log.info("full text of %s: %d pages, %d passages from %s", paper_id, len(pages), n, source)
    return text_info(paper_id)  # type: ignore[return-value]


def _record_failure(paper_id: str, status: str, source: str | None, error: str) -> PaperTextInfo:
    """Record a failed / unavailable try; an already indexed text stays (its row just notes the error)."""
    with db.transaction() as c:
        kept = c.execute(
            "UPDATE paper_texts SET error = ? WHERE paper_id = ? AND status = 'ready'",
            (f"refetch failed: {error}", paper_id),
        ).rowcount
        if not kept:
            _upsert(paper_id, status, source, error=error)
    log.info("full text of %s: %s (%s)", paper_id, status, error)
    return text_info(paper_id)  # type: ignore[return-value]


# ------------------------------------------------------------------------------------------------
# Fetching
# ------------------------------------------------------------------------------------------------
def _paper(paper_id: str) -> sqlite3.Row | None:
    return db.conn().execute("SELECT id, arxiv_id, title FROM papers WHERE id = ?", (paper_id,)).fetchone()


def _fetch(paper: sqlite3.Row, run: _Run) -> PaperTextInfo | None:
    """Try the paper's sources in order and record the outcome. None: deferred (nothing could be tried)."""
    pid = paper["id"]
    sources: list[tuple[str, Callable[[], bytes]]] = []
    blocked = ""                       # a source exists but can't be tried now
    if paper["arxiv_id"]:
        if run.arxiv_ok:
            sources.append(("arxiv", _arxiv_source(paper["arxiv_id"], run)))
        else:
            blocked = "arXiv is not answering; try again later"
    key = _zotero_pdf_key(pid)
    if key:
        if _zotero_connected():
            sources.append(("zotero", lambda: _download_zotero(key)))
        else:
            blocked = blocked or "the PDF is stored in Zotero, which is not connected"
    failure: tuple[str, str | None, str] | None = None
    for name, download in sources:
        try:
            return _store(pid, name, extract_pages(download()))
        except Unavailable as e:
            outcome = ("unavailable", name, str(e))
        except FetchError as e:
            outcome = ("failed", name, str(e))
        if failure is None or failure[0] == "unavailable":   # a retryable failure wins
            failure = outcome
    if blocked and (failure is None or failure[0] == "unavailable"):
        if run.defer:
            run.deferred = blocked
            return None
        failure = ("failed", None, blocked)
    return _record_failure(pid, *(failure or ("unavailable", None, NO_SOURCE)))


def fetch_one(paper_id: str, *, force: bool = False) -> PaperTextInfo:
    """Fetch a paper's full text now (synchronous; "fetch now"). An indexed text is kept unless force.

    Ignores the job's retry cap. Raises LookupError for an unknown paper; every other problem is
    recorded on the paper's paper_texts row and returned.
    """
    paper = _paper(paper_id)
    if paper is None:
        raise LookupError(f"paper not found: {paper_id}")
    current = text_info(paper_id)
    if current is not None and current.status == "ready" and not force:
        return current
    if _pdftotext() is None:
        return _record_failure(paper_id, "failed", None, PDFTOTEXT_MISSING)
    info = _fetch(paper, _Run(defer=False))
    assert info is not None  # defer=False always records an outcome
    if info.status == "ready" and info.error is None:
        passages.submit_embed()
    return info


# ------------------------------------------------------------------------------------------------
# Job
# ------------------------------------------------------------------------------------------------
def _ids(value: Any) -> list[str]:
    items = [value] if isinstance(value, str) else (value or [])
    return list(dict.fromkeys(str(i) for i in items if i))


def _library_ids() -> list[str]:
    """Every library paper with a PDF source, oldest-added first (a forced sweep)."""
    rows = db.conn().execute(
        f"SELECT p.id FROM papers p WHERE p.status != 'inbox' AND {_HAS_SOURCE} ORDER BY p.added_at, p.id"
    ).fetchall()
    return [r[0] for r in rows]


def _due_library() -> list[str]:
    """Library papers (not inbox) with a PDF source that are due, never-tried first, then oldest-added first."""
    return [r["id"] for r in db.conn().execute(
        _SELECT + f"p.status != 'inbox' AND {_HAS_SOURCE} AND {_DUE} ORDER BY tried, p.added_at, p.id"
    )]


def _due_sample() -> int:
    """How many sample-library papers are due: the sweep leaves them for a run started by hand."""
    from . import demo

    sample = demo.paper_ids()
    return sum(1 for pid in _due_library() if pid in sample) if sample else 0


def _candidates(requested: list[str], *, force: bool, include_sample: bool = False) -> list[str]:
    """Ids to try: requested ones first (all with force, else the due ones), then the library's due papers.

    Each group never-tried first, then oldest-added first. The sweep leaves the sample library alone unless
    include_sample (no downloads for papers the user didn't add until they ask); asking for one of its papers
    still fetches it.
    """
    from . import demo

    c = db.conn()
    rows: list[sqlite3.Row] = []
    for i in range(0, len(requested), 500):
        part = requested[i:i + 500]
        where = f"p.id IN ({','.join('?' * len(part))})" + ("" if force else f" AND {_DUE}")
        rows += c.execute(_SELECT + where, part).fetchall()
    first = [r["id"] for r in sorted(rows, key=lambda r: (r["tried"], r["added_at"], r["id"]))]
    skip = set(first) | (set() if include_sample else demo.paper_ids())
    return first + [pid for pid in _due_library() if pid not in skip]


def _describe(info: PaperTextInfo | None, run: _Run) -> str:
    if info is None:
        return f"skipped for now ({run.deferred})"
    if info.status == "ready":
        return f"{info.pages} pages from {info.source}" + (f" (kept; {info.error})" if info.error else "")
    return f"{info.status}: {info.error}"


@jobs.job("fulltext", "Download paper PDFs (arXiv, Zotero) and index their full text for passage search")
def run_fulltext(ctx: jobs.JobContext) -> dict[str, Any]:
    force = bool(ctx.args.get("force"))
    include_sample = bool(ctx.args.get("include_sample"))
    requested = _ids(ctx.args.get("paper_ids"))
    if force and not requested:
        requested = _library_ids()
    ids = _candidates(requested, force=force, include_sample=include_sample)
    if not ids:
        waiting = 0 if include_sample else _due_sample()
        ctx.progress(
            f"nothing to fetch now: the {waiting} sample papers are fetched only when you ask (Settings → Full text "
            "→ Fetch missing full texts, or Fetch now on a paper)" if waiting
            else "nothing to fetch: every library paper with a PDF source has been tried"
        )
        return {"candidates": 0, "processed": 0, "ready": 0, "unavailable": 0, "failed": 0, "deferred": 0,
                "remaining": 0, "sample_waiting": waiting}
    if _pdftotext() is None:
        raise RuntimeError(PDFTOTEXT_MISSING)
    batch, rest = ids[:RUN_LIMIT], ids[RUN_LIMIT:]
    ctx.progress(f"{len(ids)} papers to fetch" + (f"; {len(batch)} in this run" if rest else ""))
    run = _Run()
    counts: Counter[str] = Counter()
    for n, pid in enumerate(batch, start=1):
        try:
            paper = _paper(pid)
            if paper is None:          # deleted meanwhile
                continue
            info = _fetch(paper, run)
        except Exception as e:
            log.exception("full text of %s failed", pid)
            try:  # recorded, so the retry cap applies to this error too
                _record_failure(pid, "failed", None, f"{type(e).__name__}: {e}")
            except Exception:  # noqa: BLE001, S110 - e.g. the paper was deleted meanwhile
                pass
            counts["failed"] += 1
            ctx.progress(f"{n}/{len(batch)} {pid}: error {type(e).__name__}: {e}")
            continue
        counts[info.status if info else "deferred"] += 1
        ctx.progress(f"{n}/{len(batch)} {pid}: {_describe(info, run)}")
    if counts["ready"]:
        passages.submit_embed()
    stopped = not run.arxiv_ok
    if rest and not stopped:
        wanted = set(requested)
        carry = [i for i in rest if i in wanted]
        follow_up: dict[str, Any] = ({"paper_ids": carry} | ({"force": True} if force else {})) if carry else {}
        ctx.chain("fulltext", follow_up | ({"include_sample": True} if include_sample else {}))
    summary = (
        f"done: {counts['ready']} indexed, {counts['unavailable']} unavailable, {counts['failed']} failed"
        + (f", {counts['deferred']} skipped for now" if counts["deferred"] else "")
        + (" (arXiv stopped answering; the rest waits for the next run)" if stopped else "")
        + (f"; {len(rest)} more in a follow-up run" if rest and not stopped else "")
    )
    ctx.progress(summary)
    return {
        "candidates": len(ids), "processed": len(batch), "ready": counts["ready"],
        "unavailable": counts["unavailable"], "failed": counts["failed"], "deferred": counts["deferred"],
        "remaining": len(rest), "arxiv_stopped": stopped,
    }


def submit(paper_ids: list[str] | None = None, *, force: bool = False) -> None:
    """Queue the fulltext job (deduplicated; trigger 'chain'). For other modules' hooks: never raises."""
    args: dict[str, Any] = {}
    if paper_ids:
        args["paper_ids"] = _ids(paper_ids)
    if force:
        args["force"] = True
    try:
        jobs.submit("fulltext", args, trigger="chain")
    except Exception as e:  # noqa: BLE001 - indexing must not fail the caller
        log.warning("could not submit fulltext: %s", e)


# ------------------------------------------------------------------------------------------------
# Reads
# ------------------------------------------------------------------------------------------------
_SPEC = re.compile(r"(\d*)(-?)(\d*)")


def parse_page_spec(spec: str | None) -> tuple[int, int | None]:
    """'3' → (3, 3), '3-5' → (3, 5), '7-' → (7, None), '-4' → (1, 4); None / '' / 'all' → (1, None)."""
    s = "".join((spec or "").split()).lower()
    if s in ("", "all"):
        return 1, None
    m = _SPEC.fullmatch(s)
    if not m or not (m[1] or m[3]) or (not m[2] and m[3]):
        raise ValueError(f"invalid pages {spec!r}; use e.g. 3, 3-5 or 7-")
    if not m[2]:
        first = last = int(m[1])
    else:
        first = int(m[1]) if m[1] else 1
        last = int(m[3]) if m[3] else None
    if first < 1 or (last is not None and last < first):
        raise ValueError(f"invalid pages {spec!r}; pages start at 1 and ranges go upwards")
    return first, last


def pages(paper_id: str, spec: str | None = None) -> PaperTextPages:
    """The paper's text for pages `spec` (see parse_page_spec; None = all), reassembled from its passages.

    Pages without text (figures, blank pages) come back empty. LookupError when the paper has no indexed
    text; ValueError for a bad spec or one starting past the last page.
    """
    info = text_info(paper_id)
    if info is None or info.status != "ready":
        why = f" ({info.status}: {info.error})" if info is not None else ""
        raise LookupError(f"no full text for paper {paper_id}{why}")
    first, last = parse_page_spec(spec)
    total = info.pages or passages.paper_page_count(paper_id)
    if first > total:
        raise ValueError(f"page {first} is past the end: the paper has {total} pages")
    last = total if last is None else min(last, total)
    found = dict(passages.paper_pages(paper_id, first, last))
    return PaperTextPages(
        paper_id=paper_id, total_pages=total,
        pages=[PageText(page=p, text=found.get(p, "")) for p in range(first, last + 1)],
    )


def status() -> FullTextStatus:
    c = db.conn()
    eligible = f"FROM papers p WHERE p.status != 'inbox' AND {_HAS_SOURCE}"
    counts = {r[0]: int(r[1]) for r in c.execute("SELECT status, count(*) FROM paper_texts GROUP BY status")}
    chunks, embedded = passages.chunk_counts()
    return FullTextStatus(
        eligible=int(c.execute(f"SELECT count(*) {eligible}").fetchone()[0]),
        ready=counts.get("ready", 0),
        failed=counts.get("failed", 0),
        unavailable=counts.get("unavailable", 0),
        pending=int(c.execute(
            f"SELECT count(*) {eligible} AND NOT EXISTS (SELECT 1 FROM paper_texts t WHERE t.paper_id = p.id)"
        ).fetchone()[0]),
        sample_due=_due_sample(),
        chunks=chunks,
        embedded=embedded,
    )
