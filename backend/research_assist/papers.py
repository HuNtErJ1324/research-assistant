"""Paper repository: lookups, upserts, user edits, status changes, history events, alphaXiv outbox.

Canonical paper ids (see migrations/001_init.sql): the bare arXiv id for arXiv papers, "ax:<uuid>" for
private alphaXiv uploads, "url:<sha1[:12]>" otherwise. JSON list columns (authors, categories, orgs,
tags) are python lists in and out of this module.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

from . import arxiv, claude_cli, db, jobs
from .models import (
    BulkPatch,
    FolderInfo,
    FolderRef,
    PaperBriefMention,
    PaperDetail,
    PaperEvent,
    PaperPatch,
    PaperQA,
    PaperSummary,
    PaperTextInfo,
    TagCount,
)

log = logging.getLogger(__name__)

STATUSES = ("inbox", "to_read", "reading", "done", "archived")
LIBRARY_STATUSES = ("to_read", "reading", "done", "archived")
SOURCES = ("alphaxiv", "import", "brief", "discover", "manual")
JSON_LIST_COLUMNS = ("authors", "categories", "orgs", "tags")

# Metadata columns that upsert_paper fills when the stored value is empty.
_FILL_COLUMNS = (
    "alphaxiv_id", "title", "authors", "abstract", "published_date", "updated_date", "categories",
    "orgs", "url", "pdf_url", "est_minutes", "overview", "overview_fetched_at", "venue", "doi",
)
# Columns where fresh arXiv metadata (fields carrying metadata_fetched_at) is authoritative.
_ARXIV_COLUMNS = ("title", "authors", "abstract", "published_date", "updated_date", "categories")
_CHUNK = 500  # ids per IN (...) query
_MAX_TAG_LEN = 64

_FOLDER_ORDER = {"default-to-read": 0, "default-reading": 1, "default-completed": 2}

# Origins that bring in papers from another library or a reference list. The status they carry says
# where the paper sits there, not that the user started or finished it today, and neither source has
# those dates: such rows (and inbox papers they promote) keep started_at / finished_at NULL rather than
# a made-up "now" that the brief would read as recent reading activity.
BULK_ORIGINS = frozenset({"alphaxiv_sync", "zotero_sync", "import"})


def alphaxiv_abs_url(arxiv_id: str) -> str:
    return f"https://www.alphaxiv.org/abs/{arxiv_id}"


def normalize_tags(tags: Iterable[str] | None) -> list[str]:
    """Lowercase, trimmed, inner whitespace collapsed, unique (first occurrence wins), no empties."""
    out: list[str] = []
    for t in tags or []:
        if not isinstance(t, str):
            continue
        norm = " ".join(t.strip().lstrip("#").lower().split())[:_MAX_TAG_LEN]
        if norm and norm not in out:
            out.append(norm)
    return out


def paper_id_for(arxiv_id: str | None = None, alphaxiv_id: str | None = None, url: str | None = None) -> str:
    """Canonical paper id from whatever identifiers are known (arXiv id preferred)."""
    if arxiv_id:
        return arxiv.normalize_arxiv_id(arxiv_id) or arxiv_id.strip()
    if alphaxiv_id:
        ax = alphaxiv_id.strip()
        # alphaXiv's universal_paper_id is the arXiv id for public papers.
        found = arxiv.normalize_arxiv_id(ax)
        if found:
            return found
        return ax if ax.startswith("ax:") else f"ax:{ax}"
    if url:
        found = arxiv.normalize_arxiv_id(url)
        if found:
            return found
        return "url:" + hashlib.sha1(url.strip().encode()).hexdigest()[:12]
    raise ValueError("paper_id_for needs an arXiv id, an alphaXiv id or a URL")


def _chunks(items: list[str], size: int = _CHUNK) -> Iterable[list[str]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _decode(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    for col in JSON_LIST_COLUMNS:
        if col in d:
            v = db.loads(d[col], [])
            d[col] = v if isinstance(v, list) else []
    return d


def _empty(v: Any) -> bool:
    return v is None or v == "" or v == [] or (isinstance(v, str) and not v.strip())


# ------------------------------------------------------------------------------------------------
# Reads
# ------------------------------------------------------------------------------------------------
def get_paper(paper_id: str) -> dict[str, Any] | None:
    """The paper row as a dict (JSON columns decoded), or None."""
    row = db.conn().execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
    return _decode(row) if row else None


def resolve_paper_id(ref: str) -> str | None:
    """Id of an existing paper given its id or any arXiv reference form (version, URL, "arXiv:...")."""
    c = db.conn()
    if c.execute("SELECT 1 FROM papers WHERE id = ?", (ref,)).fetchone():
        return ref
    aid = arxiv.normalize_arxiv_id(ref)
    if aid:
        row = c.execute("SELECT id FROM papers WHERE id = ? OR arxiv_id = ?", (aid, aid)).fetchone()
        if row:
            return row["id"]
    return None


def _folders_for(ids: list[str]) -> dict[str, list[FolderRef]]:
    out: dict[str, list[FolderRef]] = {}
    c = db.conn()
    for chunk in _chunks(ids):
        rows = c.execute(
            "SELECT pf.paper_id, f.folder_id, f.name, f.type FROM paper_folders pf "
            f"JOIN folders f ON f.folder_id = pf.folder_id WHERE pf.paper_id IN ({','.join('?' * len(chunk))}) "
            "ORDER BY f.name",
            chunk,
        ).fetchall()
        for r in rows:
            out.setdefault(r["paper_id"], []).append(FolderRef(folder_id=r["folder_id"], name=r["name"], type=r["type"]))
    return out


def _summary_fields(d: dict[str, Any], folders: list[FolderRef]) -> dict[str, Any]:
    aid = d.get("arxiv_id")
    return {
        "id": d["id"],
        "arxiv_id": aid,
        "title": d["title"],
        "authors": d["authors"],
        "abstract": d["abstract"] or "",
        "published_date": d["published_date"],
        "categories": d["categories"],
        "url": d["url"] or (alphaxiv_abs_url(aid) if aid else None),
        "pdf_url": d["pdf_url"] or (arxiv.pdf_url(aid) if aid else None),
        "source": d["source"],
        "status": d["status"],
        "priority": d["priority"] or 0,
        "rating": d["rating"],
        "tags": d["tags"],
        "folders": folders,
        "in_alphaxiv": bool(d["in_alphaxiv"]),
        "has_notes": bool((d["notes"] or "").strip()),
        "est_minutes": d["est_minutes"],
        "venue": d.get("venue"),
        "cite_key": d.get("cite_key"),
        "added_at": d["added_at"],
        "status_changed_at": d["status_changed_at"],
    }


def get_summaries(ids: list[str]) -> dict[str, PaperSummary]:
    """PaperSummary (with folders) for each existing id; unknown ids are omitted."""
    unique = list(dict.fromkeys(ids))
    if not unique:
        return {}
    c = db.conn()
    rows: list[dict[str, Any]] = []
    for chunk in _chunks(unique):
        rows += [
            _decode(r)
            for r in c.execute(f"SELECT * FROM papers WHERE id IN ({','.join('?' * len(chunk))})", chunk)
        ]
    folders = _folders_for([r["id"] for r in rows])
    return {r["id"]: PaperSummary(**_summary_fields(r, folders.get(r["id"], []))) for r in rows}


def get_detail(paper_id: str) -> PaperDetail | None:
    d = get_paper(paper_id)
    if d is None:
        return None
    c = db.conn()
    events = [
        PaperEvent(**dict(r))
        for r in c.execute(
            "SELECT kind, from_value, to_value, origin, at FROM paper_events WHERE paper_id = ? "
            "ORDER BY at DESC, id DESC LIMIT 50",
            (paper_id,),
        )
    ]
    qa = [
        PaperQA(**dict(r))
        for r in c.execute(
            "SELECT id, question, answer_md, status, error, created_at FROM paper_qa WHERE paper_id = ? "
            "ORDER BY created_at DESC, id DESC",
            (paper_id,),
        )
    ]
    mentions = [
        PaperBriefMention(brief_date=r["date"], section=r["section"], reason=r["reason"], feedback=r["feedback"])
        for r in c.execute(
            "SELECT b.date, bi.section, bi.reason, bi.feedback FROM brief_items bi "
            "JOIN briefs b ON b.id = bi.brief_id WHERE bi.paper_id = ? ORDER BY b.date DESC, bi.id DESC",
            (paper_id,),
        )
    ]
    from . import annotations, documents, projects

    zkey, zurl = _zotero_link(c, paper_id)
    text_row = c.execute("SELECT * FROM paper_texts WHERE paper_id = ?", (paper_id,)).fetchone()
    return PaperDetail(
        **_summary_fields(d, _folders_for([paper_id]).get(paper_id, [])),
        notes=d["notes"] or "",
        orgs=d["orgs"],
        overview=d["overview"],
        overview_fetched_at=d["overview_fetched_at"],
        started_at=d["started_at"],
        finished_at=d["finished_at"],
        events=events,
        qa=qa,
        brief_mentions=mentions,
        projects=projects.paper_projects(paper_id),
        doi=d.get("doi"),
        zotero_key=zkey,
        zotero_url=zurl,
        annotations=annotations.for_paper(paper_id),
        full_text=text_info_from_row(text_row) if text_row else None,
        documents=documents.for_paper(paper_id),
    )


def text_info_from_row(r: sqlite3.Row) -> PaperTextInfo:
    return PaperTextInfo(status=r["status"], source=r["source"], pages=r["pages"], chars=r["chars"],
                         error=r["error"], fetched_at=r["fetched_at"])


def _zotero_link(c: sqlite3.Connection, paper_id: str) -> tuple[str | None, str | None]:
    """(item key, web URL) of the Zotero item mirroring this paper; the URL needs the connected username."""
    row = c.execute(
        "SELECT item_key FROM zotero_items WHERE paper_id = ? ORDER BY synced_at DESC, item_key LIMIT 1", (paper_id,)
    ).fetchone()
    if row is None:
        return None, None
    state = db.get_kv("zotero")
    username = state.get("username") if isinstance(state, dict) else None
    url = f"https://www.zotero.org/{quote(username)}/items/{row['item_key']}" if username else None
    return row["item_key"], url


def library_ids(statuses: Iterable[str] = LIBRARY_STATUSES) -> set[str]:
    sts = list(statuses)
    if not sts:
        return set()
    rows = db.conn().execute(
        f"SELECT id FROM papers WHERE status IN ({','.join('?' * len(sts))})", sts
    ).fetchall()
    return {r["id"] for r in rows}


def list_tags() -> list[TagCount]:
    """Tags used by library papers (not inbox), most used first."""
    rows = db.conn().execute(
        "SELECT j.value AS tag, count(*) AS n FROM papers p, "
        "json_each(CASE WHEN json_valid(p.tags) THEN p.tags ELSE '[]' END) j "
        "WHERE p.status != 'inbox' GROUP BY j.value ORDER BY n DESC, tag"
    ).fetchall()
    return [TagCount(tag=r["tag"], count=r["n"]) for r in rows if isinstance(r["tag"], str)]


def list_folders() -> list[FolderInfo]:
    """Mirrored alphaXiv folders (default folders first) with the number of local papers in each."""
    rows = db.conn().execute(
        "SELECT f.folder_id, f.name, f.type, count(pf.paper_id) AS n FROM folders f "
        "LEFT JOIN paper_folders pf ON pf.folder_id = f.folder_id GROUP BY f.folder_id"
    ).fetchall()
    infos = [FolderInfo(folder_id=r["folder_id"], name=r["name"], type=r["type"], paper_count=r["n"]) for r in rows]
    infos.sort(key=lambda f: (_FOLDER_ORDER.get(f.type, 3 if f.type == "custom" else 4), f.name.lower()))
    return infos


# ------------------------------------------------------------------------------------------------
# Writes
# ------------------------------------------------------------------------------------------------
def _check_status(status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"invalid status {status!r}")


def _insert_event(
    c: sqlite3.Connection, paper_id: str, kind: str, from_value: Any, to_value: Any, origin: str, at: str
) -> None:
    c.execute(
        "INSERT INTO paper_events(paper_id, kind, from_value, to_value, origin, at) VALUES (?, ?, ?, ?, ?, ?)",
        (paper_id, kind, None if from_value is None else str(from_value),
         None if to_value is None else str(to_value), origin, at),
    )


def record_event(paper_id: str, kind: str, from_value: Any, to_value: Any, origin: str) -> None:
    """Append a row to the paper's history."""
    _insert_event(db.conn(), paper_id, kind, from_value, to_value, origin, db.now_iso())


def _update_row(c: sqlite3.Connection, paper_id: str, updates: dict[str, Any]) -> None:
    if not updates:
        return
    cols = list(updates)
    vals = [db.dumps(updates[k]) if k in JSON_LIST_COLUMNS else updates[k] for k in cols]
    c.execute(f"UPDATE papers SET {', '.join(f'{k} = ?' for k in cols)} WHERE id = ?", (*vals, paper_id))


def _status_updates(
    row: sqlite3.Row | dict[str, Any], status: str, now: str, *, reading_dates: bool = True
) -> dict[str, Any]:
    """Column updates for a status change; reading_dates=False leaves started_at/finished_at alone."""
    u: dict[str, Any] = {"status": status, "status_changed_at": now, "updated_at": now}
    if reading_dates and status == "reading" and not row["started_at"]:
        u["started_at"] = now
    if reading_dates and status == "done":
        u["finished_at"] = now
    return u


def _apply_status(
    c: sqlite3.Connection, row: sqlite3.Row, status: str, origin: str, now: str, *, reading_dates: bool = True
) -> bool:
    """Change the status inside a transaction; returns True if an alphaXiv push op was enqueued."""
    _check_status(status)
    if row["status"] == status:
        return False
    _update_row(c, row["id"], _status_updates(row, status, now, reading_dates=reading_dates))
    _insert_event(c, row["id"], "status", row["status"], status, origin, now)
    if origin == "alphaxiv_sync" or not (row["arxiv_id"] or row["alphaxiv_id"]):
        return False
    if not db.get_settings().alphaxiv_two_way_sync:
        return False
    return _enqueue_row(c, row["id"], "set_status", {"status": status}, now)


def _enqueue_row(c: sqlite3.Connection, paper_id: str, op: str, args: dict[str, Any], now: str) -> bool:
    """Queue an alphaXiv write; returns False (and queues nothing) for a paper of the sample library."""
    from . import demo

    if paper_id in demo.paper_ids():
        return False
    c.execute(
        "UPDATE alphaxiv_outbox SET status = 'superseded', updated_at = ? "
        "WHERE paper_id = ? AND op = ? AND status = 'pending'",
        (now, paper_id, op),
    )
    c.execute(
        "INSERT INTO alphaxiv_outbox(op, paper_id, args, status, created_at, updated_at) "
        "VALUES (?, ?, ?, 'pending', ?, ?)",
        (op, paper_id, db.dumps(args), now, now),
    )
    return True


def submit_outbox() -> None:
    """Kick the outbox processor (if the alphaxiv module registered it). Never raises.

    Not while the harness is missing or signed out: the run could only fail (and use up the ops' attempts). The
    ops stay pending, and the scheduler pushes them once the harness is signed in (scheduler._alphaxiv_ready).
    """
    if "alphaxiv_outbox" not in jobs.registered_kinds():
        return
    try:
        if not claude_cli.can_run():
            return
    except Exception as e:  # noqa: BLE001 - a status check must not fail the user's edit
        log.warning("could not check the agent harness before pushing to alphaXiv: %s", e)
        return
    try:
        jobs.submit("alphaxiv_outbox", trigger="chain")
    except Exception as e:  # noqa: BLE001 - a push failure must not fail the user's edit
        log.warning("could not submit alphaxiv_outbox: %s", e)


def enqueue_alphaxiv(paper_id: str, op: str, args: dict[str, Any], *, submit: bool = True) -> bool:
    """Queue a write to alphaXiv, superseding older pending ops of the same kind for this paper.

    Returns False when nothing was queued (sample-library papers never reach alphaXiv).
    """
    with db.transaction() as c:
        queued = _enqueue_row(c, paper_id, op, args, db.now_iso())
    if queued and submit:
        submit_outbox()
    return queued


def push_status_if_enabled(paper_id: str, *, submit: bool = True) -> bool:
    """Enqueue set_status with the paper's current status when two-way sync is on (used for additions)."""
    row = get_paper(paper_id)
    if row is None or not (row["arxiv_id"] or row["alphaxiv_id"]):
        return False
    if row["status"] == "inbox" or not db.get_settings().alphaxiv_two_way_sync:
        return False
    return enqueue_alphaxiv(paper_id, "set_status", {"status": row["status"]}, submit=submit)


def fields_from_meta(meta: arxiv.ArxivMeta) -> dict[str, Any]:
    """upsert_paper fields for fresh arXiv metadata (marks metadata_fetched_at, so it refreshes too)."""
    return {
        "arxiv_id": meta.arxiv_id,
        "title": meta.title,
        "authors": list(meta.authors),
        "abstract": meta.abstract,
        "published_date": meta.published_date,
        "updated_date": meta.updated_date,
        "categories": list(meta.categories),
        "metadata_fetched_at": db.now_iso(),
    }


def set_status(paper_id: str, status: str, *, origin: str = "ui", reading_dates: bool = True) -> None:
    """Change a paper's status (timestamps + history event); pushes to alphaXiv when two-way sync is on.

    reading_dates=False keeps started_at/finished_at as they are: for a status learnt from another
    library rather than a change made now (e.g. what the first alphaXiv sync finds in Completed).
    Raises LookupError for an unknown paper, ValueError for an invalid status. Same status = no-op.
    """
    with db.transaction() as c:
        row = c.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
        if row is None:
            raise LookupError(f"paper not found: {paper_id}")
        pushed = _apply_status(c, row, status, origin, db.now_iso(), reading_dates=reading_dates)
    if pushed:
        submit_outbox()


def upsert_paper(fields: dict[str, Any], *, origin: str, status: str | None = None) -> tuple[str, bool]:
    """Insert a paper or merge metadata into the existing row. Returns (paper_id, created).

    New rows: `status` (or fields["status"], default 'to_read'), source from fields (default 'manual'),
    user fields (priority, tags, notes, rating) from `fields`, an 'added' event. For arXiv papers url /
    pdf_url are the alphaXiv abs page / arXiv PDF.
    Existing rows: missing metadata is filled, nothing is blanked; when `fields` carries
    metadata_fetched_at (fresh arXiv data) title/authors/abstract/dates/categories are refreshed. User
    fields and status are left alone, except that an 'inbox' row is promoted when `status` is given
    (then fields' priority/tags apply too). No alphaXiv push happens here; callers decide.
    """
    f = dict(fields)
    aid = arxiv.normalize_arxiv_id(f.get("arxiv_id")) if f.get("arxiv_id") else None
    pid = f.get("id") or paper_id_for(arxiv_id=aid, alphaxiv_id=f.get("alphaxiv_id"), url=f.get("url"))
    if aid is None and arxiv.normalize_arxiv_id(pid) == pid:
        aid = pid
    now = db.now_iso()
    with db.transaction() as c:
        row = c.execute(
            "SELECT * FROM papers WHERE id = ? OR (? IS NOT NULL AND arxiv_id = ?) LIMIT 1", (pid, aid, aid)
        ).fetchone()
        if row is None:
            _insert_paper(c, pid, aid, f, status, origin, now)
            return pid, True
        _merge_paper(c, row, aid, f, status, origin, now)
        return row["id"], False


def _insert_paper(
    c: sqlite3.Connection, pid: str, aid: str | None, f: dict[str, Any], status: str | None, origin: str, now: str
) -> None:
    st = status or f.get("status") or "to_read"
    _check_status(st)
    source = f.get("source") or "manual"
    if source not in SOURCES:
        raise ValueError(f"invalid source {source!r}")
    priority = int(f.get("priority") or 0)
    rating = f.get("rating") or None
    reading_dates = origin not in BULK_ORIGINS
    row: dict[str, Any] = {
        "id": pid,
        "arxiv_id": aid,
        "alphaxiv_id": f.get("alphaxiv_id"),
        "title": " ".join(str(f.get("title") or "").split()) or aid or pid,
        "authors": [a for a in (f.get("authors") or []) if a],
        "abstract": (f.get("abstract") or "").strip(),
        "published_date": f.get("published_date") or None,
        "updated_date": f.get("updated_date") or None,
        "categories": list(f.get("categories") or []),
        "orgs": list(f.get("orgs") or []),
        "url": alphaxiv_abs_url(aid) if aid else f.get("url"),
        "pdf_url": arxiv.pdf_url(aid) if aid else f.get("pdf_url"),
        "source": source,
        "status": st,
        "priority": max(0, min(3, priority)),
        "rating": rating if rating and 1 <= int(rating) <= 5 else None,
        "tags": normalize_tags(f.get("tags")),
        "notes": f.get("notes") or "",
        "overview": f.get("overview"),
        "overview_fetched_at": f.get("overview_fetched_at"),
        "est_minutes": f.get("est_minutes"),
        "venue": f.get("venue") or None,
        "doi": (f.get("doi") or "").strip().lower() or None,
        "in_alphaxiv": 1 if f.get("in_alphaxiv") else 0,
        "remote_status": f.get("remote_status"),
        "added_at": f.get("added_at") or now,
        "updated_at": now,
        "status_changed_at": now,
        "started_at": now if st == "reading" and reading_dates else None,
        "finished_at": now if st == "done" and reading_dates else None,
        "metadata_fetched_at": f.get("metadata_fetched_at"),
    }
    cols = list(row)
    vals = [db.dumps(row[k]) if k in JSON_LIST_COLUMNS else row[k] for k in cols]
    c.execute(f"INSERT INTO papers({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
    _insert_event(c, pid, "added", None, st, origin, now)


def _merge_paper(
    c: sqlite3.Connection, row: sqlite3.Row, aid: str | None, f: dict[str, Any], status: str | None,
    origin: str, now: str,
) -> None:
    cur = _decode(row)
    pid = cur["id"]
    from_arxiv = bool(f.get("metadata_fetched_at"))
    updates: dict[str, Any] = {}
    for col in _FILL_COLUMNS:
        if col not in f:
            continue
        new = f[col]
        if isinstance(new, str):
            new = " ".join(new.split()) if col == "title" else new.strip()
            if col == "doi":
                new = new.lower()
        elif isinstance(new, (list, tuple)):
            new = [x for x in new if x]
        if _empty(new):
            continue
        old = cur[col]
        placeholder_title = col == "title" and old in (pid, cur["arxiv_id"])
        refresh = from_arxiv and col in _ARXIV_COLUMNS
        if (_empty(old) or placeholder_title or refresh) and new != old:
            updates[col] = list(new) if isinstance(new, tuple) else new
    if aid and not cur["arxiv_id"]:
        taken = c.execute("SELECT 1 FROM papers WHERE arxiv_id = ?", (aid,)).fetchone()
        if not taken:
            updates["arxiv_id"] = aid
    if from_arxiv:
        updates["metadata_fetched_at"] = f["metadata_fetched_at"]
    if f.get("remote_status") is not None and f["remote_status"] != cur["remote_status"]:
        updates["remote_status"] = f["remote_status"]
    if f.get("in_alphaxiv") and not cur["in_alphaxiv"]:
        updates["in_alphaxiv"] = 1
    if status and cur["status"] == "inbox" and status != "inbox":
        _check_status(status)
        updates.update(_status_updates(cur, status, now, reading_dates=origin not in BULK_ORIGINS))
        _insert_event(c, pid, "status", "inbox", status, origin, now)
        if f.get("priority"):
            updates["priority"] = max(0, min(3, int(f["priority"])))
        if f.get("tags"):
            merged = normalize_tags([*cur["tags"], *f["tags"]])
            if merged != cur["tags"]:
                updates["tags"] = merged
    if updates:
        updates["updated_at"] = now
        _update_row(c, pid, updates)


def _apply_patch(
    c: sqlite3.Connection, row: sqlite3.Row, patch: PaperPatch, origin: str, now: str,
    add_tags: list[str] | None = None, remove_tags: list[str] | None = None,
) -> bool:
    """Apply a PaperPatch (+ tag additions/removals) to one row; returns True if a push was enqueued."""
    pid = row["id"]
    pushed = False
    if patch.status is not None:
        pushed = _apply_status(c, row, patch.status, origin, now)
    updates: dict[str, Any] = {}
    if patch.priority is not None and patch.priority != row["priority"]:
        updates["priority"] = patch.priority
        _insert_event(c, pid, "priority", row["priority"], patch.priority, origin, now)
    if patch.rating is not None:
        new_rating = patch.rating or None  # 0 clears
        if new_rating != row["rating"]:
            updates["rating"] = new_rating
            _insert_event(c, pid, "rating", row["rating"], new_rating, origin, now)
    old_tags = normalize_tags(db.loads(row["tags"], []))
    tags = normalize_tags(patch.tags) if patch.tags is not None else list(old_tags)
    if add_tags:
        tags = normalize_tags([*tags, *add_tags])
    if remove_tags:
        drop = set(normalize_tags(remove_tags))
        tags = [t for t in tags if t not in drop]
    if tags != old_tags:
        updates["tags"] = tags
        _insert_event(c, pid, "tags", ", ".join(old_tags), ", ".join(tags), origin, now)
    if patch.notes is not None and patch.notes != row["notes"]:
        updates["notes"] = patch.notes
        _insert_event(c, pid, "notes", None, None, origin, now)
    if "est_minutes" in patch.model_fields_set:
        est = patch.est_minutes if patch.est_minutes and patch.est_minutes > 0 else None
        if est != row["est_minutes"]:
            updates["est_minutes"] = est
    if updates:
        updates["updated_at"] = now
        _update_row(c, pid, updates)
    return pushed


def update_paper(paper_id: str, patch: PaperPatch, *, origin: str = "ui") -> PaperDetail:
    """Apply a user edit. Raises LookupError for an unknown paper."""
    with db.transaction() as c:
        row = c.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
        if row is None:
            raise LookupError(f"paper not found: {paper_id}")
        pushed = _apply_patch(c, row, patch, origin, db.now_iso())
    if pushed:
        submit_outbox()
    detail = get_detail(paper_id)
    assert detail is not None
    return detail


def bulk_update(req: BulkPatch, *, origin: str = "ui") -> int:
    """Apply one patch (+ tag additions/removals) to many papers; returns how many existed."""
    updated = 0
    pushed = False
    now = db.now_iso()
    with db.transaction() as c:
        for pid in dict.fromkeys(req.ids):
            row = c.execute("SELECT * FROM papers WHERE id = ?", (pid,)).fetchone()
            if row is None:
                continue
            updated += 1
            pushed |= _apply_patch(c, row, req.patch, origin, now, req.add_tags, req.remove_tags)
    if pushed:
        submit_outbox()
    return updated


def delete_paper(paper_id: str) -> bool:
    """Remove the local row (and its events, embedding, QA, brief items via cascade). Never touches alphaXiv."""
    return db.conn().execute("DELETE FROM papers WHERE id = ?", (paper_id,)).rowcount > 0
