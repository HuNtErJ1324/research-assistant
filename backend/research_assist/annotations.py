"""Paper annotations (docs/SOURCES.md): the user's highlights and notes on papers, mirrored from Zotero
(child notes + PDF annotations, pulled by zotero_sync) and alphaXiv (job `alphaxiv_notes_sync`).

They are read-only here and replaced by each source's next sync. Each paper's annotations are also kept
as plain text in papers.annotations, a papers_fts column, so library search finds a paper by what the
user highlighted or wrote about it.

alphaXiv has no API of its own here: `list_annotated_papers` and `get_paper_notes` go through the claude
relay (alphaxiv.call_tools) and return text, parsed by parse_annotated_list / parse_alphaxiv_notes.
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
import sqlite3
from collections.abc import Iterable
from html.parser import HTMLParser
from typing import Any

from . import alphaxiv, arxiv, db, jobs, papers
from .models import PaperAnnotation

log = logging.getLogger(__name__)

ALPHAXIV_PAGE_SIZE = 25
NOTES_BATCH = 8                 # get_paper_notes calls per claude session
STATE_KEY = "alphaxiv_notes"
MAX_PAGES = 40


# ------------------------------------------------------------------------------------------------
# Storage
# ------------------------------------------------------------------------------------------------
def upsert(
    c: sqlite3.Connection,
    paper_id: str,
    source: str,
    external_id: str,
    *,
    kind: str,
    text: str = "",
    comment: str = "",
    color: str | None = None,
    location: str | None = None,
    created_at: str | None = None,
    updated_at: str | None = None,
) -> None:
    c.execute(
        "INSERT INTO paper_annotations(paper_id, source, external_id, kind, text, comment, color, location, "
        "created_at, updated_at, synced_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(source, external_id) DO UPDATE SET paper_id = excluded.paper_id, kind = excluded.kind, "
        "text = excluded.text, comment = excluded.comment, color = excluded.color, location = excluded.location, "
        "created_at = excluded.created_at, updated_at = excluded.updated_at, synced_at = excluded.synced_at",
        (paper_id, source, external_id, kind, text.strip(), comment.strip(), color, location, created_at,
         updated_at, db.now_iso()),
    )


def delete_external(c: sqlite3.Connection, source: str, external_ids: Iterable[str]) -> set[str]:
    """Delete annotations by external id; returns the affected paper ids (refresh their text after)."""
    ids = list(external_ids)
    touched: set[str] = set()
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        marks = ",".join("?" * len(part))
        touched |= {r["paper_id"] for r in c.execute(
            f"SELECT DISTINCT paper_id FROM paper_annotations WHERE source = ? AND external_id IN ({marks})",
            [source, *part])}
        c.execute(f"DELETE FROM paper_annotations WHERE source = ? AND external_id IN ({marks})", [source, *part])
    return touched


def replace_for_paper(paper_id: str, source: str, items: list[dict[str, Any]]) -> int:
    """Make the paper's annotations from `source` exactly `items` (dicts with external_id + upsert fields)."""
    keep = {it["external_id"] for it in items}
    with db.transaction() as c:
        old = {r["external_id"] for r in c.execute(
            "SELECT external_id FROM paper_annotations WHERE paper_id = ? AND source = ?", (paper_id, source))}
        delete_external(c, source, old - keep)
        for it in items:
            upsert(c, paper_id, source, **it)
    refresh_paper_text(paper_id)
    return len(items)


def _location_key(location: str | None) -> tuple[int, int]:
    if location == "abstract":
        return (0, 0)
    m = re.search(r"\d+", location or "")
    return (0, int(m.group())) if m else (1, 0)


def for_paper(paper_id: str) -> list[PaperAnnotation]:
    """The paper's annotations in reading order: by page, then when they were made; notes without a
    location come last."""
    rows = db.conn().execute(
        "SELECT * FROM paper_annotations WHERE paper_id = ? ORDER BY created_at, id", (paper_id,)
    ).fetchall()
    items = [PaperAnnotation(
        id=r["id"], source=r["source"], kind=r["kind"], text=r["text"], comment=r["comment"], color=r["color"],
        location=r["location"], created_at=r["created_at"], updated_at=r["updated_at"],
    ) for r in rows]
    return sorted(items, key=lambda a: _location_key(a.location))


def refresh_paper_text(paper_id: str) -> None:
    """Rebuild papers.annotations (searchable plain text of every highlight, comment and note)."""
    rows = db.conn().execute(
        "SELECT text, comment FROM paper_annotations WHERE paper_id = ? ORDER BY id", (paper_id,)
    ).fetchall()
    text = "\n".join(" — ".join(p for p in (r["text"], r["comment"]) if p) for r in rows)
    db.conn().execute("UPDATE papers SET annotations = ? WHERE id = ? AND annotations != ?", (text, paper_id, text))


# ------------------------------------------------------------------------------------------------
# Zotero note HTML → text
# ------------------------------------------------------------------------------------------------
class _NoteText(HTMLParser):
    BLOCK = frozenset({"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote", "pre", "tr",
                       "br"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag in ("h1", "h2", "h3"):
            self.out.append("#" * int(tag[1]) + " ")
        elif tag == "li":
            self.out.append("- ")
        elif tag == "blockquote":
            self.out.append("> ")
        elif tag in ("strong", "b"):
            self.out.append("**")
        elif tag in ("em", "i"):
            self.out.append("*")
        elif tag == "a":
            self.href = dict(attrs).get("href")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("strong", "b"):
            self.out.append("**")
        elif tag in ("em", "i"):
            self.out.append("*")
        elif tag == "a" and self.href:
            if not self.href.startswith(("zotero:", "#")):
                self.out.append(f" ({self.href})")
            self.href = None
        if tag in self.BLOCK and tag != "li":     # list items: one line each
            self.out.append("\n")

    def handle_data(self, data: str) -> None:
        self.out.append(data)


def html_to_text(note_html: str) -> str:
    """A Zotero note (HTML) as light markdown: headings, list items, quotes, bold/italics, link targets."""
    parser = _NoteText()
    try:
        parser.feed(note_html or "")
        parser.close()
        text = "".join(parser.out)
    except Exception:  # noqa: BLE001 - malformed HTML: fall back to stripping tags
        text = html.unescape(re.sub(r"<[^>]+>", " ", note_html or ""))
    text = re.sub(r"[ \t]+\n", "\n", text.replace("\xa0", " "))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def note_title(text: str, limit: int = 120) -> str:
    first = next((ln.strip(" #*-") for ln in text.splitlines() if ln.strip(" #*-")), "Untitled note")
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


# ------------------------------------------------------------------------------------------------
# alphaXiv
# ------------------------------------------------------------------------------------------------
_LIST_ROW = re.compile(r"\[ID=([^\]]+)\]\s*\*\*(.*?)\*\*:?\s*(.*?)(?:last annotated\s+(\d{4}-\d{2}-\d{2}))?\s*$")
_HIGHLIGHT = re.compile(r"^-\s*\((?P<meta>[^)]*)\)\s*(?P<quote>.*)$")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_COLOR = re.compile(r"#[0-9a-fA-F]{6,8}")
_PAGE = re.compile(r"(?:PDF\s+)?page\s+(\d+)", re.IGNORECASE)


def parse_annotated_list(text: str) -> list[dict[str, str | None]]:
    """list_annotated_papers text → [{paper, title, last_annotated}]."""
    out = []
    for line in (text or "").splitlines():
        m = _LIST_ROW.search(line)
        if m:
            out.append({"paper": m.group(1).strip(), "title": m.group(2).strip(), "last_annotated": m.group(4)})
    return out


def _location(meta: str) -> str | None:
    if m := _PAGE.search(meta):
        return f"p. {m.group(1)}"
    low = meta.lower()
    for word in ("abstract", "overview", "blog"):
        if word in low:
            return word
    return None


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] in "\"“" and s[-1] in "\"”":
        return s[1:-1].strip()
    return s


def parse_alphaxiv_notes(paper_id: str, text: str) -> list[dict[str, Any]]:
    """get_paper_notes text → annotation items for replace_for_paper.

    Format observed: a header line, optional freeform notes, then "Highlights, oldest first:" and lines
    `- (PDF page 4, v2, #FFD70040, 2026-09-08) "quoted passage"` each optionally followed by an indented
    `Note: ...` (possibly continuing on further indented lines).
    """
    lines = (text or "").splitlines()
    items: list[dict[str, Any]] = []
    free: list[str] = []
    current: dict[str, Any] | None = None
    in_highlights = False
    for raw in lines[1:]:                       # line 0: "The user's notes on [ID=...]."
        line = raw.rstrip()
        stripped = line.strip()
        if re.match(r"^highlights\b", stripped, re.IGNORECASE):
            in_highlights = True
            continue
        m = _HIGHLIGHT.match(stripped) if in_highlights else None
        if m:
            meta = m.group("meta")
            date = _DATE.search(meta)
            color = _COLOR.search(meta)
            current = {
                "kind": "highlight",
                "text": _unquote(m.group("quote")),
                "comment": "",
                "color": color.group(0) if color else None,
                "location": _location(meta),
                "created_at": date.group(0) if date else None,
            }
            items.append(current)
            continue
        if in_highlights and current is not None and stripped:
            note = re.sub(r"^note:\s*", "", stripped, flags=re.IGNORECASE)
            current["comment"] = f"{current['comment']}\n{note}".strip()
            continue
        if not in_highlights and stripped:
            free.append(re.sub(r"^(?:freeform\s+)?notes?:\s*", "", stripped, flags=re.IGNORECASE) if not free else line)
    if any(s.strip() for s in free):
        body = "\n".join(free).strip()
        items.insert(0, {"kind": "note", "text": body, "comment": "", "color": None, "location": None,
                         "created_at": None})
    for it in items:
        key = "|".join([paper_id, it["kind"], it["location"] or "", it["text"], it["created_at"] or ""])
        it["external_id"] = f"{paper_id}:{hashlib.sha1(key.encode()).hexdigest()[:16]}"
    return items


def _ensure_paper(ref: str, title: str) -> str | None:
    """Local id of an annotated alphaXiv paper; arXiv papers missing locally are added (to_read, not pushed)."""
    pid = papers.resolve_paper_id(ref)
    if pid is not None:
        return pid
    aid = arxiv.normalize_arxiv_id(ref)
    if aid is None:
        return None
    try:
        meta = arxiv.fetch_metadata([aid]).get(aid)
    except arxiv.ArxivError as e:
        log.warning("arXiv metadata for annotated paper %s unavailable: %s", aid, e)
        meta = None
    fields = papers.fields_from_meta(meta) if meta else {"arxiv_id": aid, "title": title or aid}
    pid, _ = papers.upsert_paper({**fields, "source": "alphaxiv"}, origin="alphaxiv_sync", status="to_read")
    return pid


@jobs.job("alphaxiv_notes_sync", "Import your alphaXiv highlights and notes onto the papers they belong to")
def run_alphaxiv_notes(ctx: jobs.JobContext) -> dict[str, Any]:
    from . import demo

    ctx.progress("listing papers you annotated on alphaXiv")
    listed: list[dict[str, str | None]] = []
    for page in range(1, MAX_PAGES + 1):
        text = alphaxiv.call_tool("list_annotated_papers", {"page": page})
        rows = parse_annotated_list(text)
        listed += rows
        if len(rows) < ALPHAXIV_PAGE_SIZE:
            break
    state = db.get_kv(STATE_KEY, {}) or {}
    seen: dict[str, str | None] = {}           # every listed paper → its last-annotated date (new state)
    todo: list[tuple[str, dict[str, str | None]]] = []
    for row in listed:
        pid = _ensure_paper(str(row["paper"]), str(row["title"] or ""))
        if pid is None:
            ctx.log(f"skipped annotated item {row['paper']} (not an arXiv paper)")
            continue
        seen[pid] = row["last_annotated"]
        if state.get(pid) != row["last_annotated"] or not row["last_annotated"]:
            todo.append((pid, row))
    updated = 0
    for i in range(0, len(todo), NOTES_BATCH):
        batch = todo[i:i + NOTES_BATCH]
        ctx.progress(f"reading notes: {i}/{len(todo)} papers")
        results = alphaxiv.call_tools(
            [("get_paper_notes", {"paper_id_or_url": str(row["paper"])}) for _, row in batch], strict=False
        )
        for (pid, row), tc in zip(batch, results, strict=True):
            if tc.is_error:
                ctx.log(f"{row['paper']}: {(tc.result_text or '')[:200]}")
                seen[pid] = None               # keep what is stored; retry on the next run
                continue
            replace_for_paper(pid, "alphaxiv", parse_alphaxiv_notes(pid, tc.result_text or ""))
            updated += 1
    removed = 0
    sample = demo.paper_ids()                   # the sample library's highlights never came from alphaXiv
    with db.transaction() as c:                 # papers no longer annotated on alphaXiv
        stale = [r["paper_id"] for r in c.execute(
            "SELECT DISTINCT paper_id FROM paper_annotations WHERE source = 'alphaxiv'")
            if r["paper_id"] not in seen and r["paper_id"] not in sample]
        for pid in stale:
            removed += c.execute("DELETE FROM paper_annotations WHERE source = 'alphaxiv' AND paper_id = ?",
                                 (pid,)).rowcount
    for pid in stale:
        refresh_paper_text(pid)
    db.set_kv(STATE_KEY, {pid: when for pid, when in seen.items()})
    ctx.progress(f"done: {len(listed)} annotated papers, {updated} updated, {removed} stale annotations removed")
    return {"annotated_papers": len(listed), "updated": updated, "removed": removed}
