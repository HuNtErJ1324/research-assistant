"""Research documents (docs/SOURCES.md): notes written here, and files pulled from Google Drive, git
(Overleaf / LaTeX repositories) and standalone Zotero notes.

Notes (kind 'note') are the only editable documents; the others mirror their source and are replaced by
its next sync. Every write re-chunks the body into passages (passages.replace_document_chunks) and queues
`passages_embed`, so documents are found by passage search as well as by title/body keyword search.
Documents link to library papers: 'about' (a note on a paper) or 'cites' (a manuscript's bibliography).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterable
from typing import Any

from . import arxiv, bibtex, db, papers, passages, search
from .models import (
    DocSourceRef,
    Document,
    DocumentCreate,
    DocumentList,
    DocumentPaper,
    DocumentPatch,
    DocumentRef,
    DocumentSummary,
    ProjectRef,
    SearchAll,
)

log = logging.getLogger(__name__)

EXCERPT_CHARS = 300
_BM25 = "bm25(documents_fts, 4.0, 1.0)"
_KINDS = ("note", "gdoc", "latex", "file", "zotero_note")
_SEARCH_ALL_STATUSES = ("to_read", "reading", "done", "archived")   # not inbox (unaccepted suggestions)
_FORMATS = ("markdown", "text", "latex", "bibtex")
_CITE_RE = re.compile(r"\\(?:[a-zA-Z]*cite[a-zA-Z]*|nocite)\*?(?:\[[^\]]*\]){0,2}\{([^}]*)\}")
_ARXIV_IN_TEXT = re.compile(
    r"(?:arxiv\.org/(?:abs|pdf)/|alphaxiv\.org/(?:abs|overview)/|arXiv:\s*)(\d{4}\.\d{4,5})(?:v\d+)?", re.IGNORECASE
)


class DocumentReadOnly(ValueError):
    """The document mirrors a source (Drive, git, Zotero) and can't be edited here."""


# ------------------------------------------------------------------------------------------------
# Shaping
# ------------------------------------------------------------------------------------------------
_SELECT = (
    "SELECT d.*, p.name AS project_name, s.kind AS source_kind, s.name AS source_name, "
    "length(d.body) AS chars, (SELECT count(*) FROM document_papers dp WHERE dp.document_id = d.id) AS paper_count "
    "FROM documents d LEFT JOIN projects p ON p.id = d.project_id LEFT JOIN doc_sources s ON s.id = d.source_id"
)


def _excerpt(body: str, fmt: str) -> str:
    text = body
    if fmt == "latex":
        m = re.search(r"\\begin\{document\}", text)
        text = text[m.end():] if m else text
        text = re.sub(r"%[^\n]*", "", text)
    text = " ".join(text.split())
    return text if len(text) <= EXCERPT_CHARS else text[: EXCERPT_CHARS - 1].rstrip() + "…"


def _summary(r: sqlite3.Row) -> DocumentSummary:
    return DocumentSummary(
        id=r["id"], kind=r["kind"], title=r["title"], format=r["format"], url=r["url"],
        project=ProjectRef(id=r["project_id"], name=r["project_name"]) if r["project_id"] and r["project_name"] else None,
        source=DocSourceRef(id=r["source_id"], kind=r["source_kind"], name=r["source_name"]) if r["source_id"] else None,
        origin=r["origin"], excerpt=_excerpt(r["body"] or "", r["format"]), chars=int(r["chars"] or 0),
        paper_count=int(r["paper_count"] or 0), editable=r["kind"] == "note",
        created_at=r["created_at"], updated_at=r["updated_at"], modified_at=r["modified_at"],
    )


def get_summaries(ids: Iterable[int]) -> dict[int, DocumentSummary]:
    unique = list(dict.fromkeys(int(i) for i in ids))
    if not unique:
        return {}
    rows = db.conn().execute(f"{_SELECT} WHERE d.id IN ({','.join('?' * len(unique))})", unique).fetchall()
    return {int(r["id"]): _summary(r) for r in rows}


def get_document(doc_id: int) -> Document | None:
    row = db.conn().execute(f"{_SELECT} WHERE d.id = ?", (doc_id,)).fetchone()
    if row is None:
        return None
    links = db.conn().execute(
        "SELECT paper_id, relation FROM document_papers WHERE document_id = ? ORDER BY relation, rowid", (doc_id,)
    ).fetchall()
    summaries = papers.get_summaries([r["paper_id"] for r in links])
    return Document(
        **_summary(row).model_dump(),
        body=row["body"] or "",
        papers=[DocumentPaper(paper=summaries[r["paper_id"]], relation=r["relation"])
                for r in links if r["paper_id"] in summaries],
    )


def require(doc_id: int) -> Document:
    doc = get_document(doc_id)
    if doc is None:
        raise LookupError(f"document not found: {doc_id}")
    return doc


def list_documents(
    q: str | None = None,
    *,
    kind: str | None = None,
    project_id: int | None = None,
    source_id: int | None = None,
    paper_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> DocumentList:
    """Documents, newest first; with `q`, keyword matches on title/body by relevance."""
    if kind is not None and kind not in _KINDS:
        raise ValueError(f"invalid kind {kind!r}; expected one of {list(_KINDS)}")
    where: list[str] = ["1"]
    params: list[Any] = []
    if kind:
        where.append("d.kind = ?")
        params.append(kind)
    if project_id is not None:
        where.append("d.project_id = ?")
        params.append(project_id)
    if source_id is not None:
        where.append("d.source_id = ?")
        params.append(source_id)
    if paper_id is not None:
        where.append("d.id IN (SELECT document_id FROM document_papers WHERE paper_id = ?)")
        params.append(paper_id)
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    c = db.conn()
    match = search.fts_query(q) if q and q.strip() else None
    if q and q.strip() and not match:
        return DocumentList(items=[], total=0)
    cond = " AND ".join(where)
    try:
        if match:
            base = f"FROM documents_fts JOIN documents d ON d.id = documents_fts.rowid WHERE documents_fts MATCH ? AND {cond}"
            total = c.execute(f"SELECT count(*) {base}", [match, *params]).fetchone()[0]
            ids = [r[0] for r in c.execute(
                f"SELECT d.id, {_BM25} AS bm {base} ORDER BY bm LIMIT ? OFFSET ?", [match, *params, limit, offset])]
        else:
            total = c.execute(f"SELECT count(*) FROM documents d WHERE {cond}", params).fetchone()[0]
            ids = [r[0] for r in c.execute(
                f"SELECT d.id FROM documents d WHERE {cond} ORDER BY d.updated_at DESC, d.id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset])]
    except sqlite3.OperationalError as e:
        log.warning("document query %r failed: %s", match, e)
        return DocumentList(items=[], total=0)
    summaries = get_summaries(ids)
    return DocumentList(items=[summaries[i] for i in ids if i in summaries], total=total)


def for_paper(paper_id: str) -> list[DocumentRef]:
    rows = db.conn().execute(
        "SELECT d.id, d.kind, d.title, dp.relation FROM document_papers dp JOIN documents d ON d.id = dp.document_id "
        "WHERE dp.paper_id = ? ORDER BY d.updated_at DESC, d.id DESC",
        (paper_id,),
    ).fetchall()
    return [DocumentRef(id=r["id"], kind=r["kind"], title=r["title"], relation=r["relation"]) for r in rows]


def for_project(project_id: int, limit: int = 200) -> list[DocumentSummary]:
    return list_documents(project_id=project_id, limit=limit).items


# ------------------------------------------------------------------------------------------------
# Paper links
# ------------------------------------------------------------------------------------------------
def _resolve_papers(refs: Iterable[str]) -> list[str]:
    out: list[str] = []
    missing: list[str] = []
    for ref in refs:
        pid = papers.resolve_paper_id(str(ref).strip())
        (out.append(pid) if pid else missing.append(str(ref)))
    if missing:
        raise LookupError(f"paper not found: {', '.join(missing[:5])}")
    return list(dict.fromkeys(out))


def set_papers(doc_id: int, paper_ids: Iterable[str], relation: str = "about") -> None:
    """Replace the document's links of this relation with these (canonical) paper ids."""
    ids = list(dict.fromkeys(paper_ids))
    with db.transaction() as c:
        c.execute("DELETE FROM document_papers WHERE document_id = ? AND relation = ?", (doc_id, relation))
        c.executemany(
            "INSERT OR IGNORE INTO document_papers(document_id, paper_id, relation) VALUES (?, ?, ?)",
            [(doc_id, pid, relation) for pid in ids],
        )


def link_papers(doc_id: int, paper_ids: Iterable[str], relation: str = "about") -> None:
    """Add links (existing links keep their relation)."""
    db.conn().executemany(
        "INSERT OR IGNORE INTO document_papers(document_id, paper_id, relation) VALUES (?, ?, ?)",
        [(doc_id, pid, relation) for pid in dict.fromkeys(paper_ids)],
    )


def cited_papers(text: str, fmt: str) -> list[str]:
    """Library papers a manuscript cites: \\cite keys matching cite keys, BibTeX entries resolving (arXiv id,
    DOI, title) to library papers, and arXiv ids/URLs mentioned in the text."""
    c = db.conn()
    found: list[str] = []
    keys = {k.strip().lower() for m in _CITE_RE.finditer(text) for k in m.group(1).split(",") if k.strip()}
    if keys:
        for r in c.execute("SELECT id, lower(cite_key) AS k FROM papers WHERE cite_key IS NOT NULL"):
            if r["k"] in keys:
                found.append(r["id"])
    if fmt == "bibtex":
        try:
            entries = bibtex.parse_bibtex(text)
        except Exception as e:  # noqa: BLE001 - a malformed .bib must not fail the sync
            log.info("could not parse BibTeX for paper links: %s", e)
            entries = []
        titles: dict[str, str] | None = None
        for entry in entries:
            kind, value = bibtex.entry_to_ref(entry)
            pid = None
            if kind == "arxiv" and value:
                pid = papers.resolve_paper_id(value)
            elif kind == "doi" and value:
                row = c.execute("SELECT id FROM papers WHERE lower(doi) = lower(?)", (value,)).fetchone()
                pid = row["id"] if row else None
            if pid is None and (title := bibtex.entry_field(entry, "title")):
                if titles is None:
                    titles = {}
                    for r in c.execute("SELECT id, title FROM papers"):
                        titles.setdefault(arxiv.normalize_title(r["title"] or ""), r["id"])
                pid = titles.get(arxiv.normalize_title(bibtex.latex_to_text(title)))
            if pid is None and entry.get("ID"):
                row = c.execute("SELECT id FROM papers WHERE lower(cite_key) = lower(?)", (entry["ID"],)).fetchone()
                pid = row["id"] if row else None
            if pid:
                found.append(pid)
    for m in _ARXIV_IN_TEXT.finditer(text):
        pid = papers.resolve_paper_id(m.group(1))
        if pid:
            found.append(pid)
    return list(dict.fromkeys(found))


# ------------------------------------------------------------------------------------------------
# Notes (editable)
# ------------------------------------------------------------------------------------------------
def _check_project(c: sqlite3.Connection, project_id: int | None) -> None:
    if project_id is not None and c.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone() is None:
        raise LookupError(f"project not found: {project_id}")


def _reindex(doc_id: int, title: str, body: str) -> None:
    passages.replace_document_chunks(doc_id, f"{title}\n\n{body}" if body.strip() else title)
    passages.submit_embed()


def create_note(req: DocumentCreate, *, origin: str = "ui") -> Document:
    """A new note. Raises LookupError for an unknown project or paper."""
    title = " ".join(req.title.split())
    if not title:
        raise ValueError("title must not be empty")
    paper_ids = _resolve_papers(req.paper_ids)
    now = db.now_iso()
    with db.transaction() as c:
        _check_project(c, req.project_id)
        cur = c.execute(
            "INSERT INTO documents(kind, title, body, format, project_id, origin, created_at, updated_at) "
            "VALUES ('note', ?, ?, 'markdown', ?, ?, ?, ?)",
            (title, req.body, req.project_id, origin, now, now),
        )
        doc_id = int(cur.lastrowid)
        c.executemany(
            "INSERT OR IGNORE INTO document_papers(document_id, paper_id, relation) VALUES (?, ?, 'about')",
            [(doc_id, pid) for pid in paper_ids],
        )
    _reindex(doc_id, title, req.body)
    return require(doc_id)


def update_note(doc_id: int, patch: DocumentPatch, *, origin: str = "ui") -> Document:
    """Edit a note (title, body, project, linked papers). Raises LookupError / DocumentReadOnly."""
    row = db.conn().execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if row is None:
        raise LookupError(f"document not found: {doc_id}")
    if row["kind"] != "note":
        raise DocumentReadOnly(f"document {doc_id} mirrors {row['origin']} and is read-only here; edit the original")
    paper_ids = _resolve_papers(patch.paper_ids) if patch.paper_ids is not None else None
    updates: dict[str, Any] = {}
    if patch.title is not None and " ".join(patch.title.split()) != row["title"]:
        updates["title"] = " ".join(patch.title.split())
    if patch.body is not None and patch.body != row["body"]:
        updates["body"] = patch.body
    if "project_id" in patch.model_fields_set and patch.project_id != row["project_id"]:
        updates["project_id"] = patch.project_id
    with db.transaction() as c:
        if "project_id" in updates:
            _check_project(c, updates["project_id"])
        if updates:
            updates["updated_at"] = db.now_iso()
            c.execute(f"UPDATE documents SET {', '.join(f'{k} = ?' for k in updates)} WHERE id = ?",
                      (*updates.values(), doc_id))
        if paper_ids is not None:
            set_papers(doc_id, paper_ids, "about")
            if not updates:
                c.execute("UPDATE documents SET updated_at = ? WHERE id = ?", (db.now_iso(), doc_id))
    if "title" in updates or "body" in updates:
        _reindex(doc_id, updates.get("title", row["title"]), updates.get("body", row["body"]))
    return require(doc_id)


def append_to_note(doc_id: int, text: str, *, origin: str = "ui") -> Document:
    doc = require(doc_id)
    body = doc.body.rstrip()
    return update_note(doc_id, DocumentPatch(body=(body + "\n\n" if body else "") + text.strip()), origin=origin)


def delete_note(doc_id: int) -> None:
    row = db.conn().execute("SELECT kind, origin FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if row is None:
        raise LookupError(f"document not found: {doc_id}")
    if row["kind"] != "note":
        raise DocumentReadOnly(f"document {doc_id} mirrors {row['origin']}; remove it at the source")
    db.conn().execute("DELETE FROM documents WHERE id = ?", (doc_id,))


# ------------------------------------------------------------------------------------------------
# Synced documents (sources.py, zotero.py)
# ------------------------------------------------------------------------------------------------
def upsert_synced(
    *,
    kind: str,
    source_id: int | None,
    external_id: str,
    title: str,
    body: str,
    format: str = "text",
    url: str | None = None,
    project_id: int | None = None,
    origin: str,
    modified_at: str | None = None,
    reindex: bool = True,
) -> tuple[int, bool]:
    """Insert or update a mirrored document. Returns (id, body/title changed). Re-chunks on change."""
    if kind not in _KINDS or kind == "note":
        raise ValueError(f"invalid synced document kind {kind!r}")
    if format not in _FORMATS:
        raise ValueError(f"invalid format {format!r}")
    title = " ".join((title or "").split()) or external_id
    now = db.now_iso()
    with db.transaction() as c:
        if source_id is not None:
            row = c.execute("SELECT * FROM documents WHERE source_id = ? AND external_id = ?",
                            (source_id, external_id)).fetchone()
        else:
            row = c.execute("SELECT * FROM documents WHERE kind = ? AND external_id = ? AND source_id IS NULL",
                            (kind, external_id)).fetchone()
        if row is None:
            cur = c.execute(
                "INSERT INTO documents(kind, source_id, external_id, title, body, format, url, project_id, origin, "
                "created_at, updated_at, modified_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (kind, source_id, external_id, title, body, format, url, project_id, origin, now, now, modified_at),
            )
            doc_id, changed = int(cur.lastrowid), True
        else:
            doc_id = int(row["id"])
            changed = row["title"] != title or row["body"] != body
            meta_changed = (row["url"] != url or row["project_id"] != project_id or row["format"] != format
                            or row["kind"] != kind or row["modified_at"] != modified_at)
            if changed or meta_changed:
                c.execute(
                    "UPDATE documents SET kind = ?, title = ?, body = ?, format = ?, url = ?, project_id = ?, "
                    "modified_at = ?, updated_at = ? WHERE id = ?",
                    (kind, title, body, format, url, project_id, modified_at, now if changed else row["updated_at"],
                     doc_id),
                )
    if changed and reindex:
        passages.replace_document_chunks(doc_id, f"{title}\n\n{body}")
    return doc_id, changed


def delete_synced(source_id: int, keep_external_ids: set[str]) -> int:
    """Delete the source's documents whose external id is not in `keep_external_ids`. Returns the count."""
    rows = db.conn().execute("SELECT id, external_id FROM documents WHERE source_id = ?", (source_id,)).fetchall()
    gone = [r["id"] for r in rows if r["external_id"] not in keep_external_ids]
    if gone:
        db.conn().execute(f"DELETE FROM documents WHERE id IN ({','.join('?' * len(gone))})", gone)
    return len(gone)


def delete_zotero_notes(keys: Iterable[str]) -> int:
    keys = list(keys)
    if not keys:
        return 0
    return db.conn().execute(
        f"DELETE FROM documents WHERE kind = 'zotero_note' AND external_id IN ({','.join('?' * len(keys))})", keys
    ).rowcount


# ------------------------------------------------------------------------------------------------
# Everything at once
# ------------------------------------------------------------------------------------------------
def search_all(q: str, limit: int = 8) -> SearchAll:
    """Papers (library search), passages (full texts + documents) and documents matching `q`."""
    q = (q or "").strip()
    if not q:
        return SearchAll()
    limit = max(1, min(int(limit), 20))
    return SearchAll(
        papers=search.search_papers(q, status=list(_SEARCH_ALL_STATUSES), limit=limit).items,
        passages=passages.search_passages(q, limit=limit).items,
        documents=list_documents(q, limit=limit).items,
    )
