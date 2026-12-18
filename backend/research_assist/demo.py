"""The sample library: a small, realistic library to explore before connecting any account.

A fresh install has nothing to show until alphaXiv, Zotero or an import fills it, and those need accounts.
So the first start of an empty database loads a sample library (RA_DEMO=0 turns this off): ~30 real arXiv
papers across four topics, with made-up reading state, notes, highlights, interests, two research projects
with their GitHub repos, and three daily briefs with feedback, dated relative to the day it is loaded.

The papers' metadata and BibTeX (demo_data/arxiv.json) were fetched from arXiv once and are stored
verbatim, so loading needs no network and no enrichment job touches them. Everything made up lives in
demo_data/sample.json.

What was loaded is recorded under the 'demo' state key. Those papers never reach alphaXiv: the outbox
skips them (papers._enqueue_row), the alphaXiv notes sync leaves their highlights alone, and the nightly
full-text sweep skips them. A paper the user's own alphaXiv library also holds stops being sample data
at the next sync (release()).

Its days follow the timezone (follow_timezone()). In Docker it is loaded before the browser's zone is
known, so it is first dated in UTC; when the zone then changes (the web app adopts the browser's, or the user
picks one), the sample moves with it: today's brief stays today's, and everything keeps its local time of day.

`clear()` (Settings, the banner, POST /api/demo/clear or `research-assist demo clear`) removes it all,
keeping papers that alphaXiv, Zotero or one of the user's own projects also has, minus the made-up notes,
tags and ratings. A cleared library is never seeded again automatically; `seed()` (POST /api/demo/seed,
`research-assist demo seed`) loads it again.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import annotations, arxiv, bibtex, db, passages, papers, projects

log = logging.getLogger(__name__)

DATA_DIR = Path(__file__).parent / "demo_data"
STATE_KEY = "demo"
SAMPLE_MODEL = "sample data"          # briefs.model: the Today page shows it under each sample brief
HIGHLIGHT_PREFIX = "demo:"            # paper_annotations.external_id of sample highlights


class DemoError(RuntimeError):
    """The sample library can't be loaded (e.g. it is already there)."""


# ------------------------------------------------------------------------------------------------
# Data and state
# ------------------------------------------------------------------------------------------------
@cache
def _arxiv() -> dict[str, dict[str, Any]]:
    data = json.loads((DATA_DIR / "arxiv.json").read_text(encoding="utf-8"))
    return {p["arxiv_id"]: p for p in data["papers"]}


@cache
def _sample() -> dict[str, Any]:
    return json.loads((DATA_DIR / "sample.json").read_text(encoding="utf-8"))


def state() -> dict[str, Any]:
    v = db.get_kv(STATE_KEY, {})
    return v if isinstance(v, dict) else {}


def paper_ids() -> set[str]:
    """Ids of the sample papers still in the library (empty when it was never loaded or was cleared)."""
    return set(state().get("papers") or [])


def is_loaded() -> bool:
    return bool(state().get("seeded_at"))


def summary() -> dict[str, Any] | None:
    """For /api/status: None unless the sample library is loaded."""
    s = state()
    if not s.get("seeded_at"):
        return None
    return {"papers": len(s.get("papers") or []), "seeded_at": s["seeded_at"]}


def database_empty() -> bool:
    """Nothing the user made or synced yet, and the sample library was never loaded (or cleared)."""
    c = db.conn()
    if state():
        return False
    for table in ("papers", "projects", "documents", "interests", "briefs", "doc_sources"):
        if c.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            return False
    return True


# ------------------------------------------------------------------------------------------------
# Seeding
# ------------------------------------------------------------------------------------------------
class _Clock:
    """Timestamps `days` before the day of loading, at a given local hour (never in the future)."""

    def __init__(self) -> None:
        self.tz = db.tz()
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.today: date = self.now.astimezone(self.tz).date()

    def day(self, days: int) -> str:
        return (self.today - timedelta(days=days)).isoformat()

    def at(self, days: int, hour: float = 9.0) -> str:
        local = datetime.combine(self.today - timedelta(days=days), time(0), self.tz) + timedelta(hours=hour)
        t = min(local.astimezone(UTC), self.now - timedelta(minutes=5))
        return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def _event(c: Any, pid: str, kind: str, old: Any, new: Any, origin: str, at: str) -> None:
    c.execute(
        "INSERT INTO paper_events(paper_id, kind, from_value, to_value, origin, at) VALUES (?, ?, ?, ?, ?, ?)",
        (pid, kind, None if old is None else str(old), None if new is None else str(new), origin, at),
    )


def _insert_paper(c: Any, clock: _Clock, meta: dict[str, Any], s: dict[str, Any], *, source: str,
                  status: str, added: str, origin: str) -> None:
    aid = meta["arxiv_id"]
    started = clock.at(s["started"], 20.5) if s.get("started") is not None else None
    finished = clock.at(s["finished"], 21.5) if s.get("finished") is not None else None
    changed = finished or started or (clock.at(s["archived"], 18) if s.get("archived") is not None else added)
    row = {
        "id": aid, "arxiv_id": aid, "title": meta["title"], "authors": db.dumps(meta["authors"]),
        "abstract": meta["abstract"], "published_date": meta["published_date"],
        "updated_date": meta["updated_date"], "categories": db.dumps(meta["categories"]),
        "url": papers.alphaxiv_abs_url(aid), "pdf_url": arxiv.pdf_url(aid), "source": source,
        "status": status, "priority": int(s.get("priority") or 0), "rating": s.get("rating"),
        "tags": db.dumps(papers.normalize_tags(s.get("tags"))), "notes": s.get("notes") or "",
        "est_minutes": s.get("est_minutes"), "in_alphaxiv": 0, "added_at": added, "updated_at": changed,
        "status_changed_at": changed, "started_at": started, "finished_at": finished,
        "metadata_fetched_at": clock.at(0, 0),
    }
    c.execute(f"INSERT INTO papers({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
    _event(c, aid, "added", None, "inbox" if source == "brief" else "to_read", origin, added)
    if started:
        _event(c, aid, "status", "to_read", "reading", "ui", started)
    if finished:
        _event(c, aid, "status", "reading", "done", "ui", finished)
        if s.get("rating"):
            _event(c, aid, "rating", None, s["rating"], "ui", finished)
    if status == "archived":
        _event(c, aid, "status", "to_read", "archived", "ui", changed)
    if meta.get("bibtex"):
        bibtex.store_entry(aid, meta["bibtex"], "arxiv")


def seed() -> dict[str, Any]:
    """Load the sample library. Raises DemoError if it is loaded already.

    Papers, projects and briefs the database already has are left alone (and not recorded as sample
    data). Writes no jobs: the caller (server startup) computes the embeddings.
    """
    if is_loaded():
        raise DemoError("the sample library is already loaded")
    clock = _Clock()
    meta = _arxiv()
    sample = _sample()
    rec: dict[str, Any] = {"papers": [], "projects": [], "documents": [], "interests": [], "briefs": [],
                           "repos": []}
    with db.transaction() as c:
        existing = {r[0] for r in c.execute("SELECT id FROM papers")}

        def new_paper(aid: str) -> bool:
            return aid not in existing and aid not in rec["papers"]

        # Library papers.
        for aid, s in sample["papers"].items():
            if not new_paper(aid):
                continue
            _insert_paper(c, clock, meta[aid], s, source="manual", status=s["status"],
                          added=clock.at(s["added"], 12), origin="ui")
            rec["papers"].append(aid)

        # Briefs, oldest first; their "new" papers enter the database as brief suggestions.
        for b in sorted(sample["briefs"], key=lambda b: -b["days"]):
            date_s = clock.day(b["days"])
            if c.execute("SELECT 1 FROM briefs WHERE date = ?", (date_s,)).fetchone():
                continue
            written = clock.at(b["days"], 7)
            for it in b["items"]:
                aid = it["paper"]
                if new_paper(aid):
                    fb = it.get("feedback")
                    status = {"saved": "to_read", "dismissed": "archived"}.get(fb or "", "inbox")
                    _insert_paper(c, clock, meta[aid], {"est_minutes": it.get("est_minutes")}, source="brief",
                                  status=status, added=written, origin="brief")
                    if status != "inbox":
                        _event(c, aid, "status", "inbox", status, "ui", clock.at(b["days"], 9))
                        c.execute("UPDATE papers SET status_changed_at = ?, updated_at = ? WHERE id = ?",
                                  (clock.at(b["days"], 9), clock.at(b["days"], 9), aid))
                    rec["papers"].append(aid)
            cur = c.execute(
                "INSERT INTO briefs(date, status, kind, model, headline, intro_md, nudges, created_at, finished_at) "
                "VALUES (?, 'ready', 'ai', ?, ?, ?, ?, ?, ?)",
                (date_s, SAMPLE_MODEL, b["headline"], b["intro_md"], db.dumps(b["nudges"]), written, written),
            )
            brief_id = int(cur.lastrowid)
            ranks: dict[str, int] = {}
            for it in b["items"]:
                ranks[it["section"]] = ranks.get(it["section"], 0) + 1
                fb = it.get("feedback")
                fb_at = clock.at(b["days"], 9) if fb else None
                c.execute(
                    "INSERT INTO brief_items(brief_id, paper_id, section, rank, reason, takeaways, connects_to, "
                    "est_minutes, feedback, feedback_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (brief_id, it["paper"], it["section"], ranks[it["section"]], it["reason"],
                     db.dumps(it["takeaways"]), db.dumps(it["connects_to"]), it.get("est_minutes"), fb, fb_at),
                )
                if fb:
                    _event(c, it["paper"], "feedback", None, fb, "ui", fb_at)
            rec["briefs"].append(brief_id)

        # Highlights (as if synced from alphaXiv).
        for n, h in enumerate(sample["highlights"], start=1):
            if h["paper"] not in rec["papers"]:
                continue
            at = clock.at(h["days"], 21)
            annotations.upsert(c, h["paper"], "alphaxiv", f"{HIGHLIGHT_PREFIX}{n}", kind="highlight",
                               text=h["text"], comment=h.get("comment") or "", color=h.get("color"),
                               location="abstract", created_at=at, updated_at=at)

        # Interests.
        for i in sample["interests"]:
            at = clock.at(i["days"], 8)
            cur = c.execute(
                "INSERT INTO interests(label, description, keywords, weight, source, active, rationale, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (i["label"], i["description"], db.dumps(i["keywords"]), i["weight"], i["source"],
                 1 if i.get("active", True) else 0, i.get("rationale"), at, at),
            )
            rec["interests"].append(int(cur.lastrowid))

        # GitHub repos (as a GitHub refresh would have stored them).
        for g in sample["github"]:
            if c.execute("SELECT 1 FROM github_projects WHERE lower(full_name) = lower(?)",
                         (g["full_name"],)).fetchone():
                continue
            activity = [{"kind": a["kind"], "text": a["text"], "at": clock.at(a["days"], 16)} for a in g["activity"]]
            c.execute(
                "INSERT INTO github_projects(full_name, description, language, topics, html_url, private, pushed_at, "
                "last_activity_at, activity, readme_excerpt, summary, keywords, included, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, 1, ?)",
                (g["full_name"], g["description"], g["language"], db.dumps(g["topics"]),
                 f"https://github.com/{g['full_name']}", clock.at(g["pushed"], 16), activity[0]["at"],
                 db.dumps(activity), g["readme_excerpt"], g["summary"], db.dumps(g["keywords"]), clock.at(0, 0)),
            )
            rec["repos"].append(g["full_name"])

        # Projects with their repos and papers.
        project_ids: dict[str, int] = {}
        for p in sample["projects"]:
            slug = projects.slugify(p["name"])
            if c.execute("SELECT 1 FROM projects WHERE slug = ?", (slug,)).fetchone():
                continue
            at = clock.at(p["days"], 10)
            cur = c.execute(
                "INSERT INTO projects(name, slug, description, status, use_in_brief, created_at, updated_at) "
                "VALUES (?, ?, ?, 'active', 1, ?, ?)",
                (p["name"], slug, p["description"], at, clock.at(1, 10)),
            )
            pid = int(cur.lastrowid)
            project_ids[p["name"]] = pid
            for repo in p["repos"]:
                c.execute("INSERT INTO project_repos(project_id, full_name, added_at) VALUES (?, ?, ?)", (pid, repo, at))
            for n, pp in enumerate(p["papers"]):
                c.execute(
                    "INSERT OR IGNORE INTO project_papers(project_id, paper_id, role, note, added_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (pid, pp["id"], pp["role"], pp["note"], clock.at(p["days"] - n % 5, 10.5)),
                )
            rec["projects"].append(pid)

        # Notes.
        for nt in sample["notes"]:
            at = clock.at(nt["days"], 19)
            cur = c.execute(
                "INSERT INTO documents(kind, title, body, format, project_id, origin, created_at, updated_at) "
                "VALUES ('note', ?, ?, 'markdown', ?, 'ui', ?, ?)",
                (nt["title"], nt["body"], project_ids.get(nt["project"] or ""), at, at),
            )
            doc_id = int(cur.lastrowid)
            c.executemany(
                "INSERT OR IGNORE INTO document_papers(document_id, paper_id, relation) VALUES (?, ?, 'about')",
                [(doc_id, aid) for aid in nt["papers"]],
            )
            passages.replace_document_chunks(doc_id, f"{nt['title']}\n\n{nt['body']}")
            rec["documents"].append(doc_id)

        db.set_kv(STATE_KEY, {"seeded_at": db.now_iso(), "zone": clock.tz.key, **rec})
    for aid in {h["paper"] for h in sample["highlights"]} & set(rec["papers"]):
        annotations.refresh_paper_text(aid)
    for b in rec["briefs"]:
        _render_brief(b)
    log.info("loaded the sample library: %d papers, %d projects, %d briefs",
             len(rec["papers"]), len(rec["projects"]), len(rec["briefs"]))
    return {k: len(v) for k, v in rec.items()}


def _render_brief(brief_id: int) -> None:
    from . import brief as brief_mod

    row = db.conn().execute("SELECT date FROM briefs WHERE id = ?", (brief_id,)).fetchone()
    model = brief_mod.get_brief(row["date"]) if row is not None else None
    if model is not None:
        db.conn().execute("UPDATE briefs SET markdown = ? WHERE id = ?", (brief_mod.render_markdown(model), brief_id))


def autoseed() -> bool:
    """Load the sample library into an empty database (server startup). Never raises."""
    from .config import get_config

    if not get_config().demo_autoseed:
        return False
    try:
        if not database_empty():
            return False
        seed()
        return True
    except Exception as e:  # noqa: BLE001 - the sample library must never block startup
        log.warning("could not load the sample library: %s", e)
        return False


# ------------------------------------------------------------------------------------------------
# Following the timezone
# ------------------------------------------------------------------------------------------------
def follow_timezone() -> bool:
    """Re-date the sample library for the current timezone if it was loaded in another one. True if it moved.

    Each sample timestamp keeps its local time of day and its distance in days from the day of loading,
    now counted in the new zone (and stays before the moment of loading); brief dates move by the change
    in that day. Rows written after loading are the user's and stay as they are.
    """
    s = state()
    if not s.get("seeded_at") or not s.get("zone"):
        return False
    new = db.tz()
    if new.key == s["zone"]:
        return False
    try:
        old = ZoneInfo(s["zone"])
    except Exception:  # noqa: BLE001 - a zone this machine doesn't know: keep the dates
        db.set_kv(STATE_KEY, {**s, "zone": new.key})
        return False
    seeded = db.parse_iso(s["seeded_at"])
    assert seeded is not None
    shift = seeded.astimezone(new).date() - seeded.astimezone(old).date()
    latest = seeded - timedelta(minutes=5)

    def moved(value: Any) -> Any:
        t = db.parse_iso(value) if isinstance(value, str) else None
        if t is None or t >= seeded:
            return value
        local = t.astimezone(old)
        at = datetime.combine(local.date() + shift, local.time(), new).astimezone(UTC)
        return min(at, latest).strftime("%Y-%m-%dT%H:%M:%SZ")

    def ids_sql(ids: list[Any]) -> str:
        return ",".join("?" * len(ids))

    paper_ids, brief_ids = s.get("papers") or [], s.get("briefs") or []
    with db.transaction() as c:
        def remap(table: str, cols: tuple[str, ...], where: str, params: list[Any],
                  convert: Callable[[str, Any], Any] | None = None) -> None:
            sql = f"SELECT rowid AS row_id, {', '.join(cols)} FROM {table} WHERE {where}"
            for row in c.execute(sql, params).fetchall():
                values = [(convert or (lambda _col, v: moved(v)))(col, row[col]) for col in cols]
                if values != [row[col] for col in cols]:
                    c.execute(f"UPDATE {table} SET {', '.join(f'{col} = ?' for col in cols)} WHERE rowid = ?",
                              (*values, row["row_id"]))

        if paper_ids:
            remap("papers", ("added_at", "updated_at", "status_changed_at", "started_at", "finished_at",
                             "metadata_fetched_at"), f"id IN ({ids_sql(paper_ids)})", paper_ids)
            remap("paper_events", ("at",), f"paper_id IN ({ids_sql(paper_ids)})", paper_ids)
        if brief_ids:
            # One date per day is allowed: move the briefs in the direction of the shift, front one first.
            order = "DESC" if shift.days > 0 else "ASC"
            for b in c.execute(f"SELECT id, date FROM briefs WHERE id IN ({ids_sql(brief_ids)}) ORDER BY date {order}",
                               brief_ids).fetchall():
                day = (date.fromisoformat(b["date"]) + shift).isoformat()
                if day != b["date"] and not c.execute("SELECT 1 FROM briefs WHERE date = ?", (day,)).fetchone():
                    c.execute("UPDATE briefs SET date = ? WHERE id = ?", (day, b["id"]))
            remap("briefs", ("created_at", "finished_at"), f"id IN ({ids_sql(brief_ids)})", brief_ids)
            remap("brief_items", ("feedback_at",), f"brief_id IN ({ids_sql(brief_ids)})", brief_ids)
        remap("paper_annotations", ("created_at", "updated_at"), "source = 'alphaxiv' AND external_id LIKE ?",
              [HIGHLIGHT_PREFIX + "%"])
        for table, key in (("interests", "interests"), ("projects", "projects"), ("documents", "documents")):
            ids = s.get(key) or []
            if ids:
                remap(table, ("created_at", "updated_at"), f"id IN ({ids_sql(ids)})", ids)
        project_ids = s.get("projects") or []
        if project_ids:
            for table in ("project_repos", "project_papers"):
                remap(table, ("added_at",), f"project_id IN ({ids_sql(project_ids)})", project_ids)
        repos = s.get("repos") or []
        if repos:
            def repo_value(col: str, v: Any) -> Any:
                if col != "activity":
                    return moved(v)
                return db.dumps([{**a, "at": moved(a.get("at"))} for a in db.loads(v, [])])

            remap("github_projects", ("pushed_at", "last_activity_at", "activity", "updated_at"),
                  f"full_name IN ({ids_sql(repos)})", repos, repo_value)
        db.set_kv(STATE_KEY, {**s, "zone": new.key})
    for b in brief_ids:
        _render_brief(b)
    log.info("moved the sample library from %s to %s (%+d days)", old.key, new.key, shift.days)
    return True


# ------------------------------------------------------------------------------------------------
# Leaving sample data behind
# ------------------------------------------------------------------------------------------------
def _strip_made_up(c: Any, aid: str) -> None:
    """Undo the made-up notes, tags, rating and priority of a sample paper the user still has elsewhere
    (only where the user hasn't changed them) and drop its sample highlights."""
    s = _sample()["papers"].get(aid, {})
    row = c.execute("SELECT notes, tags, rating, priority FROM papers WHERE id = ?", (aid,)).fetchone()
    if row is None:
        return
    updates: dict[str, Any] = {}
    if s.get("notes") and row["notes"] == s["notes"]:
        updates["notes"] = ""
    if s.get("tags") and db.loads(row["tags"], []) == papers.normalize_tags(s["tags"]):
        updates["tags"] = "[]"
    if s.get("rating") and row["rating"] == s["rating"]:
        updates["rating"] = None
    if s.get("priority") and row["priority"] == s["priority"]:
        updates["priority"] = 0
    if updates:
        c.execute(f"UPDATE papers SET {', '.join(f'{k} = ?' for k in updates)} WHERE id = ?",
                  (*updates.values(), aid))
    c.execute("DELETE FROM paper_annotations WHERE paper_id = ? AND source = 'alphaxiv' AND external_id LIKE ?",
              (aid, HIGHLIGHT_PREFIX + "%"))


def release(ids: set[str] | list[str]) -> list[str]:
    """Papers the user's own alphaXiv library holds stop being sample data (alphaXiv sync)."""
    s = state()
    mine = set(s.get("papers") or []) & set(ids)
    if not mine:
        return []
    with db.transaction() as c:
        for aid in mine:
            _strip_made_up(c, aid)
        db.set_kv(STATE_KEY, {**s, "papers": [p for p in s["papers"] if p not in mine]})
    for aid in mine:
        annotations.refresh_paper_text(aid)
    return sorted(mine)


def clear() -> dict[str, int]:
    """Remove the sample library. Papers alphaXiv, Zotero or one of the user's own projects also has are
    kept (without the made-up notes, tags and ratings); notes the user edited are kept too."""
    s = state()
    if not s.get("seeded_at"):
        return {"papers": 0, "kept": 0, "projects": 0, "documents": 0, "briefs": 0, "interests": 0}

    def ids_sql(n: int) -> str:
        return ",".join("?" * n)

    removed = dict.fromkeys(("papers", "kept", "projects", "documents", "briefs", "interests"), 0)
    kept: list[str] = []
    with db.transaction() as c:
        for table, key in (("briefs", "briefs"), ("projects", "projects"), ("interests", "interests")):
            ids = s.get(key) or []
            if ids:
                removed[key] = c.execute(f"DELETE FROM {table} WHERE id IN ({ids_sql(len(ids))})", ids).rowcount
        docs = s.get("documents") or []
        if docs:
            removed["documents"] = c.execute(
                f"DELETE FROM documents WHERE id IN ({ids_sql(len(docs))}) AND updated_at = created_at", docs
            ).rowcount
        repos = s.get("repos") or []
        if repos:
            c.execute(f"DELETE FROM github_projects WHERE full_name IN ({ids_sql(len(repos))})", repos)
        for aid in s.get("papers") or []:
            keep = c.execute(
                "SELECT 1 FROM papers p WHERE p.id = ? AND (p.in_alphaxiv = 1 "
                "OR EXISTS (SELECT 1 FROM zotero_items z WHERE z.paper_id = p.id) "
                "OR EXISTS (SELECT 1 FROM project_papers pp WHERE pp.paper_id = p.id) "
                "OR EXISTS (SELECT 1 FROM document_papers dp WHERE dp.paper_id = p.id))",
                (aid,),
            ).fetchone()
            if keep:
                _strip_made_up(c, aid)
                kept.append(aid)
            else:
                removed["papers"] += c.execute("DELETE FROM papers WHERE id = ?", (aid,)).rowcount
        c.execute("DELETE FROM paper_annotations WHERE source = 'alphaxiv' AND external_id LIKE ?",
                  (HIGHLIGHT_PREFIX + "%",))
        db.set_kv(STATE_KEY, {"cleared_at": db.now_iso()})
    for aid in kept:
        annotations.refresh_paper_text(aid)
    removed["kept"] = len(kept)
    log.info("removed the sample library: %s", removed)
    return removed
