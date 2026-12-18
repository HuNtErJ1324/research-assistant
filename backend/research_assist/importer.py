"""Add papers from pasted references: arXiv ids/URLs, alphaXiv URLs, arXiv DOIs, titles, BibTeX.

Resolution: arXiv ids are looked up with one batched fetch_metadata call; titles are matched against
the local library first, then arXiv title search (one request every 3 s, so at most 25 per request).
BibTeX (parsed by bibtex.parse_bibtex) naming an arXiv paper resolves like an arXiv id; any other
entry matches a local paper by DOI or title, else becomes a non-arXiv paper (``doi:<doi>`` or
``bib:<key>``, no network). Imported entries are kept as the paper's BibTeX (source 'imported') when it
has none, and the entry's key becomes the paper's cite key when the paper has none and it is free.
Plain non-arXiv links are reported as unresolved.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from . import arxiv, bibtex, db, fulltext, jobs, papers
from .models import (
    AddPaperRequest,
    ImportRequest,
    ImportResult,
    ImportUnresolved,
    PaperDetail,
)

log = logging.getLogger(__name__)

MAX_REFERENCES = 500
MAX_TITLE_LOOKUPS = 25
MIN_TITLE_WORDS = 3

_URL_TOKEN = re.compile(r"(?:https?://|www\.)\S+", re.I)
_DOI_TOKEN = re.compile(r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)?(10\.\d{4,9}/\S+)$", re.I)
_BULLET = re.compile(r"^(?:[-*•+>]\s+|\d{1,4}[.)]\s+|\[\d{1,4}\]\s*)")
_COMMENT_PREFIXES = ("#", "//", "%")

NOT_ARXIV = "not an arXiv paper (only arXiv and alphaXiv links can be added for now)"
NOT_RECOGNISED = (
    "not recognised: expected an arXiv id or URL, an alphaXiv URL, an arXiv DOI, a BibTeX entry "
    f"or a paper title ({MIN_TITLE_WORDS}+ words)"
)


@dataclass
class ParsedRef:
    line: str                     # the input line (or a BibTeX entry label) for reporting
    arxiv_id: str | None = None
    url: str | None = None        # a non-arXiv link (DOI links included)
    title: str | None = None
    entry: dict[str, Any] | None = None   # the parsed BibTeX entry, when the reference is one
    error: str | None = None      # why a BibTeX entry could not be read


class RefError(ValueError):
    """A single reference could not be added; status_code is the HTTP status to report."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


# ------------------------------------------------------------------------------------------------
# Parsing
# ------------------------------------------------------------------------------------------------
def _bib_ref(entry: dict[str, Any]) -> ParsedRef:
    key = entry.get("ID") or ""
    title = bibtex.latex_to_text(bibtex.entry_field(entry, "title"))
    label = f"@{entry.get('ENTRYTYPE') or 'entry'}{{{key}}}" + (f" {title}" if title else "")
    if "_error" in entry:
        return ParsedRef(line=label if key else (entry.get("_raw") or label)[:120], error=entry["_error"])
    kind, value = bibtex.entry_to_ref(entry)
    if kind == "arxiv":
        return ParsedRef(line=label, arxiv_id=value, entry=entry)
    return ParsedRef(line=label, title=title or None, entry=entry)


def _parse_line(raw: str) -> ParsedRef | None:
    line = raw.strip()
    if not line or line.startswith(_COMMENT_PREFIXES):
        return None
    line = _BULLET.sub("", line).strip()
    if not line:
        return None
    aid = arxiv.normalize_arxiv_id(line) or arxiv.normalize_arxiv_id(line.split()[0])
    if aid:
        return ParsedRef(line=line, arxiv_id=aid)
    doi = _DOI_TOKEN.match(line)
    if doi:
        return ParsedRef(line=line, url=f"https://doi.org/{doi.group(1)}")
    urls = _URL_TOKEN.findall(line)
    rest = _URL_TOKEN.sub(" ", line)
    words = re.findall(r"\w+", rest)
    if len(words) >= MIN_TITLE_WORDS:
        return ParsedRef(line=line, title=" ".join(rest.split()).strip(" -–—|:,;"))
    if urls:
        return ParsedRef(line=line, url=urls[0])
    return ParsedRef(line=line)


def parse_references(text: str) -> list[ParsedRef]:
    """Split pasted text into references (BibTeX entries + one reference per remaining line), deduped.

    Plain lines set exactly one of arxiv_id / title / url (none if unrecognised). BibTeX entries carry
    `entry` plus arxiv_id (arXiv papers) or title, or `error` when the entry couldn't be parsed.
    """
    refs: list[ParsedRef] = []
    leftover: list[str] = []
    bib_parts: list[str] = []
    pos = 0
    for _kind, start, end, _closed in bibtex.find_blocks(text):
        leftover.append(text[pos:start])
        bib_parts.append(text[start:end])
        pos = end
    leftover.append(text[pos:])
    if bib_parts:
        refs += [_bib_ref(e) for e in bibtex.parse_bibtex("\n".join(bib_parts))]
    for chunk in leftover:
        for raw in chunk.splitlines():
            ref = _parse_line(raw)
            if ref is not None:
                refs.append(ref)
    seen: set[tuple[str, str]] = set()
    out: list[ParsedRef] = []
    for r in refs:
        doi = bibtex.entry_doi(r.entry) if r.entry is not None else None
        if r.error:
            key = ("line", r.line)
        elif r.arxiv_id:
            key = ("arxiv", r.arxiv_id)
        elif doi:
            key = ("doi", doi)
        elif r.title:
            key = ("title", arxiv.normalize_title(r.title))
        elif r.url:
            key = ("url", r.url.rstrip("/"))
        else:
            key = ("line", r.line)
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


# ------------------------------------------------------------------------------------------------
# Resolution
# ------------------------------------------------------------------------------------------------
def _local_titles() -> dict[str, str]:
    """normalised title → paper id for every local paper."""
    out: dict[str, str] = {}
    for r in db.conn().execute("SELECT id, title FROM papers ORDER BY added_at"):
        out.setdefault(arxiv.normalize_title(r["title"] or ""), r["id"])
    out.pop("", None)
    return out


def _submit_embed(paper_ids: list[str]) -> None:
    if not paper_ids or "embed" not in jobs.registered_kinds():
        return
    try:
        jobs.submit("embed", {"paper_ids": paper_ids[:500]}, trigger="chain")
    except Exception as e:  # noqa: BLE001 - embedding is best effort; the daily job catches up
        log.warning("could not submit embed job: %s", e)


def _local_doi(doi: str) -> str | None:
    row = db.conn().execute(
        "SELECT id FROM papers WHERE doi = ? OR id = ? ORDER BY added_at LIMIT 1", (doi, f"doi:{doi}")
    ).fetchone()
    return row["id"] if row else None


def _bib_paper_id(entry: dict[str, Any], fields: dict[str, Any]) -> str:
    """Id for a new non-arXiv paper: doi:<doi>, else bib:<key> (suffixed if that id names another title)."""
    if fields["doi"]:
        return f"doi:{fields['doi']}"
    base = f"bib:{entry.get('ID') or bibtex.base_cite_key(fields['authors'], fields['published_date'], fields['title'])}"
    pid, n = base, 2
    while (row := papers.get_paper(pid)) is not None and \
            arxiv.normalize_title(row["title"]) != arxiv.normalize_title(fields["title"]):
        pid, n = f"{base}-{n}", n + 1
    return pid


def keep_entry(paper_id: str, entry: dict[str, Any]) -> None:
    """Remember an imported entry: its key becomes the paper's cite key (when free and the paper has none)
    and its text the paper's BibTeX (source 'imported') unless the paper already has one."""
    row = papers.get_paper(paper_id)
    if row is None:
        return
    if not row["cite_key"] and entry.get("ID"):
        bibtex.claim_cite_key(paper_id, str(entry["ID"]))
    if not row["bibtex"]:
        try:
            bibtex.store_entry(paper_id, entry["_text"], "imported")
        except (ValueError, LookupError) as e:
            log.warning("could not keep the imported BibTeX of %s: %s", paper_id, e)


def _promote_or_keep(pid: str, status: str, priority: int, tags: list[str], origin: str) -> bool:
    """Promote an existing inbox paper to `status`; returns True if it was promoted."""
    row = papers.get_paper(pid)
    if row is None or row["status"] != "inbox" or status == "inbox":
        return False
    papers.upsert_paper({"id": pid, "priority": priority, "tags": tags}, origin=origin, status=status)
    return True


def import_references(req: ImportRequest) -> ImportResult:
    """Resolve pasted references and add them to the library (see module docstring)."""
    refs = parse_references(req.text)
    unresolved: list[ImportUnresolved] = []
    if len(refs) > MAX_REFERENCES:
        extra = refs[MAX_REFERENCES:]
        refs = refs[:MAX_REFERENCES]
        unresolved.append(ImportUnresolved(
            line=extra[0].line + (f" (and {len(extra) - 1} more)" if len(extra) > 1 else ""),
            reason=f"too many references: at most {MAX_REFERENCES} per import; paste the rest separately",
        ))

    by_id: dict[str, ParsedRef] = {}
    metas: dict[str, arxiv.ArxivMeta] = {}
    titles: list[ParsedRef] = []
    bib_refs: list[ParsedRef] = []
    for r in refs:
        if r.error:
            unresolved.append(ImportUnresolved(line=r.line, reason=r.error))
        elif r.arxiv_id:
            by_id.setdefault(r.arxiv_id, r)
        elif r.entry is not None:
            bib_refs.append(r)
        elif r.title:
            titles.append(r)
        elif r.url:
            unresolved.append(ImportUnresolved(line=r.line, reason=NOT_ARXIV))
        else:
            unresolved.append(ImportUnresolved(line=r.line, reason=NOT_RECOGNISED))

    if titles:
        local = _local_titles()
        lookups = 0
        arxiv_error: str | None = None
        for r in titles:
            assert r.title is not None
            pid = local.get(arxiv.normalize_title(r.title))
            if pid:
                by_id.setdefault(pid, r)
                continue
            if arxiv_error:
                unresolved.append(ImportUnresolved(line=r.line, reason=f"arXiv title search failed: {arxiv_error}"))
                continue
            if lookups >= MAX_TITLE_LOOKUPS:
                unresolved.append(ImportUnresolved(
                    line=r.line,
                    reason=f"not looked up: at most {MAX_TITLE_LOOKUPS} title searches per import (arXiv allows "
                           "one request every 3 s); import it again or use its arXiv id",
                ))
                continue
            lookups += 1
            try:
                meta = arxiv.search_title(r.title)
            except arxiv.ArxivError as e:
                arxiv_error = str(e)
                unresolved.append(ImportUnresolved(line=r.line, reason=f"arXiv title search failed: {e}"))
                continue
            if meta is None:
                unresolved.append(ImportUnresolved(line=r.line, reason="no arXiv paper with a matching title"))
            else:
                metas[meta.arxiv_id] = meta
                by_id.setdefault(meta.arxiv_id, r)

    known = {pid for pid in by_id if papers.get_paper(pid) is not None}
    to_fetch = [pid for pid in by_id if pid not in known and pid not in metas]
    if to_fetch:
        try:
            metas.update(arxiv.fetch_metadata(to_fetch))
        except arxiv.ArxivError as e:
            for pid in to_fetch:
                unresolved.append(ImportUnresolved(line=by_id[pid].line, reason=f"arXiv lookup failed ({e}); try again later"))
                by_id.pop(pid)
        else:
            for pid in to_fetch:
                if pid not in metas:
                    unresolved.append(ImportUnresolved(line=by_id[pid].line, reason=f"arXiv has no paper {pid}"))
                    by_id.pop(pid)

    added: list[str] = []
    existing: list[str] = []
    changed: list[str] = []   # added or promoted → pushed to alphaXiv
    entries: dict[str, dict[str, Any]] = {}   # paper id → imported BibTeX entry to keep
    for ref_id, ref in by_id.items():
        if ref_id in known:
            pid = ref_id
            existing.append(pid)
            if _promote_or_keep(pid, req.status, 0, req.tags, "import"):
                changed.append(pid)
        else:
            fields = {**papers.fields_from_meta(metas[ref_id]), "source": "import", "tags": req.tags}
            pid, created = papers.upsert_paper(fields, origin="import", status=req.status)
            (added if created else existing).append(pid)
            if created:
                changed.append(pid)
        if ref.entry is not None:
            entries.setdefault(pid, ref.entry)

    local_titles: dict[str, str] | None = None
    for r in bib_refs:
        assert r.entry is not None
        fields = bibtex.entry_paper_fields(r.entry)
        if not bibtex.entry_field(r.entry, "title"):
            unresolved.append(ImportUnresolved(line=r.line, reason="BibTeX entry has no title"))
            continue
        pid = _local_doi(fields["doi"]) if fields["doi"] else None
        if pid is None:
            if local_titles is None:
                local_titles = _local_titles()
            pid = local_titles.get(arxiv.normalize_title(fields["title"]))
        if pid is not None:
            if pid not in existing and pid not in added:
                existing.append(pid)
            if _promote_or_keep(pid, req.status, 0, req.tags, "import"):
                changed.append(pid)
        else:
            new_fields = {**fields, "id": _bib_paper_id(r.entry, fields), "source": "import", "tags": req.tags}
            pid, created = papers.upsert_paper(new_fields, origin="import", status=req.status)
            if created:
                added.append(pid)
                if local_titles is not None:
                    local_titles.setdefault(arxiv.normalize_title(fields["title"]), pid)
            elif pid not in existing:
                existing.append(pid)
        entries.setdefault(pid, r.entry)
    for pid, entry in entries.items():
        keep_entry(pid, entry)

    if req.push_to_alphaxiv and changed:
        pushed = [pid for pid in changed if papers.push_status_if_enabled(pid, submit=False)]
        if pushed:
            papers.submit_outbox()
    _submit_embed(added)
    summaries = papers.get_summaries(added + existing)
    return ImportResult(
        added=[summaries[p] for p in added if p in summaries],
        existing=[summaries[p] for p in existing if p in summaries],
        unresolved=unresolved,
    )


def add_paper(req: AddPaperRequest, *, origin: str = "ui") -> tuple[PaperDetail, bool]:
    """Add one paper from an arXiv id/URL, alphaXiv URL, arXiv DOI or title. Returns (detail, created).

    An existing inbox paper is promoted to req.status; other existing papers are returned unchanged.
    `origin` labels the history events ("ui", or "mcp" for a coding agent).
    Raises RefError (400 not an arXiv reference, 404 not found, 502 arXiv unavailable).
    """
    ref = req.ref.strip()
    if not ref:
        raise RefError("empty reference")
    aid = arxiv.normalize_arxiv_id(ref)
    meta: arxiv.ArxivMeta | None = None
    pid: str | None = aid
    if aid is None:
        parsed = _parse_line(ref)
        if parsed is None or parsed.title is None:
            raise RefError(NOT_ARXIV if parsed is not None and parsed.url else NOT_RECOGNISED)
        pid = _local_titles().get(arxiv.normalize_title(parsed.title))
        if pid is None:
            try:
                meta = arxiv.search_title(parsed.title)
            except arxiv.ArxivError as e:
                raise RefError(f"arXiv is unavailable: {e}", 502) from e
            if meta is None:
                raise RefError(f"no arXiv paper found with a title matching {parsed.title!r}; try its arXiv id or URL", 404)
            pid = meta.arxiv_id
    assert pid is not None

    if papers.get_paper(pid) is not None:
        if _promote_or_keep(pid, req.status, req.priority, req.tags, origin) and req.push_to_alphaxiv:
            papers.push_status_if_enabled(pid)
        detail = papers.get_detail(pid)
        assert detail is not None
        return detail, False

    if meta is None:
        try:
            meta = arxiv.fetch_metadata([pid]).get(pid)
        except arxiv.ArxivError as e:
            raise RefError(f"arXiv is unavailable: {e}", 502) from e
        if meta is None:
            raise RefError(f"arXiv has no paper {pid}", 404)
    fields = {**papers.fields_from_meta(meta), "source": "manual", "priority": req.priority, "tags": req.tags}
    new_id, created = papers.upsert_paper(fields, origin=origin, status=req.status)
    if created and req.push_to_alphaxiv:
        papers.push_status_if_enabled(new_id)
    if created:
        _submit_embed([new_id])
        if req.status != "inbox":
            fulltext.submit([new_id])        # index its PDF (docs/SOURCES.md)
    detail = papers.get_detail(new_id)
    assert detail is not None
    return detail, created
