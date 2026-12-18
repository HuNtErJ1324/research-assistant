"""The daily reading brief: context gathering, agent run, validation, storage, Markdown/Atom; job 'brief'.

Job 'brief' (args {date?: 'YYYY-MM-DD', force?: bool}):
  1. A ready brief for the date is returned unchanged unless `force`; otherwise the row is (re)set to
     'running' at once, so GET /api/briefs/{date} shows progress. Regenerating keeps every item the user
     gave feedback (hidden from the brief as history, still a learning signal) and the papers they touched.
  2. Preconditions: first alphaXiv sync when the library is empty; interests.ensure_seeded().
  3. build_context(date): deterministic JSON about the user (interests, research projects, GitHub
     repos, reading state, feedback, the backlog ranked by fit). It is everything the agent knows.
  4. One agent run (settings.brief_model, read-only alphaXiv tools, OUTPUT_SCHEMA).
  5. Every paper id is verified: library ids must exist; other ids must be real arXiv papers whose title
     matches the agent's (else arXiv title search, else dropped). New papers enter the library as
     'inbox' (source 'brief') and get embedded.
  6. If the agent fails or nothing it picked survives, a deterministic brief is built from the ranked
     backlog (kind 'fallback'). Only when even that is impossible does the brief fail. An AI brief whose
     run made no successful alphaXiv search (connector down, every search failed) is saved with `error`
     saying no new papers were searched, so it never passes for a complete brief.
"""

from __future__ import annotations

import difflib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date as Date, datetime, time as dt_time, timedelta
from typing import Any, get_args

from markdown_it import MarkdownIt

from . import __version__, arxiv, claude_cli, db, jobs, papers, search
from .models import Brief, BriefItem, BriefSummary, Feedback

log = logging.getLogger(__name__)

AGENT_TOOLS = (
    "discover_papers", "get_for_you_feed", "get_hot_feed", "get_paper_content", "answer_pdf_queries",
    "list_followed_researchers", "get_researcher_papers",
)
SEARCH_TOOLS = frozenset({"discover_papers", "get_for_you_feed", "get_hot_feed", "get_researcher_papers"})
AGENT_MAX_TURNS = 40
AGENT_TIMEOUT_S = 20 * 60
AGENT_EFFORT = "medium"
AGENT_MAX_BUDGET_USD = 2.0  # observed $0.28-0.45 per brief; hard stop for runaway runs

NEW_WINDOW_DAYS = 10          # "new" = published within this many days (what the agent searches for)
NEW_MAX_AGE_DAYS = 45         # 'new' items older than this are rejected as not new
BACKLOG_LIMIT = 40            # top-ranked to-read papers in the context (+ every priority >= 2 paper)
ABSTRACT_CHARS = 700
CONTEXT_BUDGET = 60_000       # bytes of context JSON given to the agent
LIBRARY_IDS_KEEP = 100        # library_ids kept (newest first) when the context is over budget
FEATURED_BRIEFS = 7           # "recently featured" = items of this many previous briefs
MAX_PROJECTS = 8              # research projects in the context (active + use_in_brief, most recent first)
PROJECT_WEIGHT = 0.9          # ranking-profile weight of each research project
PROJECT_DESCRIPTION_CHARS = 600
PROJECT_TITLES = 20
STALLED_DAYS = 7
TITLE_MATCH_MIN = 0.6         # difflib ratio of normalised titles for an id to count as verified
SECTION_ORDER = ("focus", "skim", "new")
SECTION_TITLES = {"focus": "Focus", "skim": "Quick reads", "new": "New this week"}
DEFAULT_MINUTES = {"focus": 45, "skim": 10, "new": 10}
FEEDBACK_VALUES = frozenset(get_args(Feedback))

ATOM_NS = "http://www.w3.org/2005/Atom"
FEED_ID = "tag:research-assist,2026:briefs"
FEED_ENTRIES = 14


class BriefError(RuntimeError):
    """The brief could not be produced at all (the message is stored as the brief's error)."""


_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "paper_id": {"type": "string", "description": "copied exactly from the context or a tool result [ID=...]"},
        "title": {"type": "string", "description": "the paper's exact title"},
        "reason": {"type": "string", "description": "1-2 specific sentences: why this paper, today, for this user"},
        "takeaways": {"type": "array", "items": {"type": "string"}},
        "est_minutes": {"type": "integer"},
        "connects_to": {"type": "array", "items": {"type": "string"},
                        "description": "interest labels / research project names / repo names from the context"},
    },
    "required": ["paper_id", "title", "reason", "takeaways", "est_minutes", "connects_to"],
}
OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "one line naming today's theme"},
        "intro_md": {"type": "string", "description": "2-4 sentences of markdown"},
        "focus": _ITEM_SCHEMA,
        "skim": {"type": "array", "items": _ITEM_SCHEMA},
        "new": {"type": "array", "items": _ITEM_SCHEMA},
        "nudges": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["headline", "intro_md", "focus", "skim", "new", "nudges"],
}


# ------------------------------------------------------------------------------------------------
# Small helpers
# ------------------------------------------------------------------------------------------------
def _line(text: Any, limit: int) -> str:
    """Single line, whitespace collapsed, clipped with an ellipsis."""
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _block(text: Any, limit: int) -> str:
    """Multi-line text (markdown), trimmed and clipped."""
    s = str(text or "").strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _str_list(value: Any, max_items: int, max_len: int) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for v in value:
        s = _line(v, max_len) if isinstance(v, (str, int, float)) else ""
        if s and s not in out:
            out.append(s)
    return out[:max_items]


def _minutes(value: Any) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return max(1, min(n, 240)) if n > 0 else None


def _as_dict(obj: Any) -> dict[str, Any]:
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    return dict(obj) if isinstance(obj, dict) else {}


def parse_date(value: str | Date | None) -> Date:
    """A brief date: a date, 'YYYY-MM-DD', or None for today (configured timezone). ValueError otherwise."""
    if value is None or value == "":
        return db.today_local()
    if isinstance(value, Date):
        return value
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value)):
        raise ValueError(f"invalid date {value!r}; expected YYYY-MM-DD")
    return Date.fromisoformat(str(value))


def _local_date(iso: str | None) -> Date | None:
    dt = db.parse_iso(iso)
    return dt.astimezone(db.tz()).date() if dt else None


def _day_start_utc(day: Date) -> str:
    return datetime.combine(day, dt_time(), tzinfo=db.tz()).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def titles_match(a: str, b: str) -> bool:
    """Whether two titles name the same paper (normalised ratio >= 0.6, or one is a prefix of the other)."""
    na, nb = arxiv.normalize_title(a), arxiv.normalize_title(b)
    if not na or not nb:
        return False
    if difflib.SequenceMatcher(None, na, nb).ratio() >= TITLE_MATCH_MIN:
        return True
    short, long = sorted((na, nb), key=len)
    return len(short.split()) >= 2 and long.startswith(short + " ")  # "DeepSeek-R1" vs "DeepSeek-R1: ..."


# ------------------------------------------------------------------------------------------------
# Context
# ------------------------------------------------------------------------------------------------
def _configured_interests() -> list[dict[str, Any]]:
    try:
        from . import interests as interests_mod

        rows = [_as_dict(i) for i in interests_mod.list_interests(active_only=True)]
    except Exception as e:  # noqa: BLE001 - the interests module is optional for the brief
        log.warning("interests.list_interests unavailable (%s); reading the table directly", e)
        rows = [
            {**dict(r), "keywords": db.loads(r["keywords"], [])}
            for r in db.conn().execute("SELECT label, description, keywords, weight FROM interests WHERE active = 1")
        ]
    out = []
    for r in rows:
        if not r.get("label") or r.get("active") is False:
            continue
        out.append({
            "label": _line(r["label"], 120),
            "description": _line(r.get("description"), 500),
            "keywords": _str_list(r.get("keywords"), 12, 60),
            "weight": round(float(r.get("weight") or 0.0), 2),
        })
    out.sort(key=lambda i: (-i["weight"], i["label"].lower()))
    return out


def _library_interests() -> list[dict[str, Any]]:
    """A stand-in profile from the user's custom alphaXiv folders (when no interests exist yet)."""
    c = db.conn()
    folders = c.execute(
        "SELECT f.folder_id, f.name, count(*) AS n FROM folders f "
        "JOIN paper_folders pf ON pf.folder_id = f.folder_id "
        "JOIN papers p ON p.id = pf.paper_id AND p.status != 'inbox' "
        "WHERE f.type = 'custom' GROUP BY f.folder_id ORDER BY n DESC, f.name LIMIT 10"
    ).fetchall()
    if not folders:
        return []
    top = max(r["n"] for r in folders)
    out = []
    for f in folders:
        titles = [r["title"] for r in c.execute(
            "SELECT p.title FROM paper_folders pf JOIN papers p ON p.id = pf.paper_id "
            "WHERE pf.folder_id = ? AND p.status != 'inbox' ORDER BY p.added_at DESC, p.id LIMIT 4",
            (f["folder_id"],),
        )]
        out.append({
            "label": f["name"],
            "description": _line("Folder in the user's library, e.g.: " + "; ".join(titles), 500),
            "keywords": [],
            "weight": round(0.5 + 0.4 * f["n"] / top, 2),
        })
    return out


def _github_context() -> dict[str, Any] | None:
    try:
        from . import github

        if not github.is_connected():
            return None
        focus = github.focus_summary()
        projects = github.active_projects(included_only=True)
    except Exception as e:  # noqa: BLE001 - GitHub is an optional signal
        log.warning("GitHub signals unavailable: %s", e)
        return None
    out = []
    for p in (projects or [])[:8]:
        d = _as_dict(p)
        name = d.get("full_name") or d.get("name")
        if not name:
            continue
        out.append({
            "name": name,
            "summary": _line(d.get("summary") or d.get("description"), 400),
            "keywords": _str_list(d.get("keywords"), 10, 60),
        })
    return {"focus_summary": _line(focus, 1200) or None, "projects": out}


def _projects_context() -> list[dict[str, Any]]:
    """Active research projects with use_in_brief: name, description, repo summaries, latest paper titles."""
    try:
        from . import projects as projects_mod

        rows = projects_mod.brief_projects(max_titles=PROJECT_TITLES)
    except Exception as e:  # noqa: BLE001 - projects are an optional signal
        log.warning("research projects unavailable: %s", e)
        return []
    out = []
    for p in rows[:MAX_PROJECTS]:
        out.append({
            "name": _line(p["name"], 120),
            "description": _block(p.get("description"), PROJECT_DESCRIPTION_CHARS),
            "repos": [{"name": r["name"], "summary": _line(r.get("summary"), 400)} for r in p.get("repos", [])[:5]],
            "recent_papers": [_line(t, 160) for t in p.get("paper_titles", [])[:PROJECT_TITLES]],
        })
    return out


def _reading_now(day: Date) -> list[dict[str, Any]]:
    rows = db.conn().execute(
        "SELECT id, title, started_at, status_changed_at FROM papers WHERE status = 'reading' "
        "ORDER BY coalesce(started_at, status_changed_at), id LIMIT 20"
    ).fetchall()
    out = []
    for r in rows:
        started = r["started_at"] or r["status_changed_at"]
        sd = _local_date(started)
        out.append({
            "id": r["id"], "title": r["title"], "started_at": (started or "")[:10] or None,
            "days_in_progress": max(0, (day - sd).days) if sd else None,
        })
    return out


def _recently_done(day: Date) -> list[dict[str, Any]]:
    rows = db.conn().execute(
        "SELECT id, title, rating, notes, finished_at FROM papers WHERE status = 'done' AND finished_at >= ? "
        "ORDER BY finished_at DESC, id LIMIT 20",
        (_day_start_utc(day - timedelta(days=14)),),
    ).fetchall()
    return [
        {"id": r["id"], "title": r["title"], "rating": r["rating"], "finished": (r["finished_at"] or "")[:10],
         "notes": _line(r["notes"], 300)}
        for r in rows
    ]


def _recent_feedback(day: Date) -> list[dict[str, Any]]:
    rows = db.conn().execute(
        "SELECT bi.paper_id, p.title, bi.section, bi.feedback, b.date FROM brief_items bi "
        "JOIN briefs b ON b.id = bi.brief_id JOIN papers p ON p.id = bi.paper_id "
        "WHERE bi.feedback IS NOT NULL AND b.date >= ? AND b.date <= ? "
        "ORDER BY b.date DESC, bi.section, bi.rank LIMIT 40",
        ((day - timedelta(days=30)).isoformat(), day.isoformat()),
    ).fetchall()
    return [
        {"id": r["paper_id"], "title": r["title"], "section": r["section"], "feedback": r["feedback"],
         "date": r["date"]}
        for r in rows
    ]


def _recently_featured(day: Date) -> dict[str, str]:
    """paper id -> date of the latest of the previous FEATURED_BRIEFS ready briefs that showed it."""
    rows = db.conn().execute(
        "SELECT bi.paper_id, b.date FROM brief_items bi JOIN briefs b ON b.id = bi.brief_id "
        "WHERE b.id IN (SELECT id FROM briefs WHERE date < ? AND status = 'ready' ORDER BY date DESC LIMIT ?) "
        "ORDER BY b.date DESC, bi.id",
        (day.isoformat(), FEATURED_BRIEFS),
    ).fetchall()
    out: dict[str, str] = {}
    for r in rows:
        out.setdefault(r["paper_id"], r["date"])
    return out


def _profile(interests: list[dict[str, Any]], gh: dict[str, Any] | None,
             projects: list[dict[str, Any]] | None = None) -> list[tuple[str, float]]:
    prof = [
        (f"{i['label']}. {i['description']} {' '.join(i['keywords'])}".strip(), float(i["weight"]))
        for i in interests
    ]
    for p in (gh or {}).get("projects", []):
        prof.append((f"{p['name'].split('/')[-1]}: {p['summary']} {' '.join(p['keywords'])}".strip(), 0.6))
    for p in projects or []:
        repos = " ".join(r["summary"] for r in p["repos"] if r["summary"])
        titles = "; ".join(p["recent_papers"][:10])
        prof.append((f"{p['name']}. {p['description']} {repos} {titles}".strip(), PROJECT_WEIGHT))
    return prof


def _backlog_candidates(profile: list[tuple[str, float]], featured: dict[str, str]) -> list[dict[str, Any]]:
    c = db.conn()
    try:
        ranked = search.rank_by_profile(profile, statuses=("to_read",), limit=1_000_000)
    except Exception as e:  # noqa: BLE001 - never let ranking problems kill the brief
        log.warning("profile ranking failed (%s); using priority order", e)
        ranked = [(r["id"], 0.0) for r in c.execute(
            "SELECT id FROM papers WHERE status = 'to_read' ORDER BY priority DESC, added_at DESC, id"
        )]
    high = {r["id"] for r in c.execute("SELECT id FROM papers WHERE status = 'to_read' AND priority >= 2")}
    chosen = [(pid, s) for n, (pid, s) in enumerate(ranked) if n < BACKLOG_LIMIT or pid in high]
    summaries = papers.get_summaries([pid for pid, _ in chosen])
    out = []
    for pid, score in chosen:
        p = summaries.get(pid)
        if p is None:
            continue
        entry: dict[str, Any] = {
            "id": pid,
            "title": p.title,
            "abstract": _line(p.abstract, ABSTRACT_CHARS),
            "published_date": p.published_date,
            "added_at": p.added_at[:10],
            "priority": p.priority,
            "folders": [f.name for f in p.folders if f.type == "custom"],
            "tags": p.tags,
            "score": round(float(score), 3),
        }
        if pid in featured:
            entry["last_featured"] = featured[pid]
        out.append(entry)
    return out


_ARXIV_NEW_ID = re.compile(r"(\d{4})\.\d{4,5}", re.ASCII)


def _recent_library_ids(ids: set[str], day: Date) -> list[str]:
    """The library ids a new-paper suggestion could collide with, newest first.

    Only arXiv ids from the months in which a paper still counts as new (NEW_MAX_AGE_DAYS; the YYMM prefix
    is the month of v1). DOI / Zotero keys and older arXiv ids can never come back from an alphaXiv search
    as new work, and _arrange drops library papers from 'new' anyway, so they would only use up the budget.
    """
    cutoff = day - timedelta(days=NEW_MAX_AGE_DAYS)
    floor = f"{cutoff.year % 100:02d}{cutoff.month:02d}"
    return sorted((i for i in ids if (m := _ARXIV_NEW_ID.fullmatch(i)) and m.group(1) >= floor), reverse=True)


def _fit_budget(ctx: dict[str, Any], budget: int = CONTEXT_BUDGET) -> dict[str, Any]:
    """Shrink the context until its JSON fits in `budget` bytes, giving up the least useful parts first.

    The backlog is what the focus and quick reads are picked from, so the hints and history go before it:
    library_ids (newest kept), notes on finished papers, older feedback, long interest/repo texts. Then, in
    turn, the backlog (shorter abstracts below the top 10, drop to 25 candidates, shorter abstracts
    everywhere, drop to 10) and the projects' title lists. A last pass cuts every free-text field hard.
    """
    cands = ctx["backlog_candidates"]

    def fits() -> bool:
        return len(db.dumps(ctx).encode()) <= budget

    def keep_library_ids(n: int) -> None:
        ctx["library_ids"] = ctx["library_ids"][:n]

    def trim_history(note_chars: int, feedback: int) -> None:
        for d in ctx["recently_done"]:
            d["notes"] = _line(d["notes"], note_chars) if note_chars else ""
        ctx["feedback"] = ctx["feedback"][:feedback]

    def trim_signals(chars: int, keywords: int) -> None:
        for i in ctx["interests"]:
            i["description"] = _line(i["description"], chars)
            i["keywords"] = i["keywords"][:keywords]
        gh = ctx.get("github") or {}
        if gh.get("focus_summary"):
            gh["focus_summary"] = _line(gh["focus_summary"], chars * 2)
        for p in gh.get("projects") or []:
            p["summary"] = _line(p["summary"], chars)
        for p in ctx.get("projects") or []:
            for r in p["repos"]:
                r["summary"] = _line(r["summary"], chars)

    def shorten(start: int, chars: int) -> None:
        for c in cands[start:]:
            c["abstract"] = _line(c["abstract"], chars)

    def drop_to(n: int) -> None:
        while not fits() and len(cands) > n:
            cands.pop()

    def trim_projects(titles: int, chars: int) -> None:
        for p in ctx.get("projects") or []:
            p["recent_papers"] = p["recent_papers"][:titles]
            p["description"] = _block(p["description"], chars)

    steps = (
        lambda: keep_library_ids(LIBRARY_IDS_KEEP),
        lambda: trim_history(120, 20),
        lambda: trim_signals(250, 8),
        lambda: keep_library_ids(0),
        lambda: shorten(10, 300),
        lambda: trim_projects(10, 400),
        lambda: drop_to(25),
        lambda: shorten(0, 200),
        lambda: trim_projects(5, 250),
        lambda: drop_to(10),
        lambda: (trim_history(0, 10), trim_signals(100, 5), trim_projects(3, 150), shorten(0, 120)),
    )
    for step in steps:
        if fits():
            break
        step()
    if not fits():
        log.warning("brief context is %d bytes, over the %d byte budget", len(db.dumps(ctx).encode()), budget)
    return ctx


def build_context(date: str | Date) -> dict[str, Any]:
    """Everything the brief agent knows about the user, as compact, deterministic, JSON-ready data."""
    day = parse_date(date)
    s = db.get_settings()
    c = db.conn()
    interests = _configured_interests()
    source = "configured"
    if not interests:
        interests = _library_interests()
        source = "library_folders" if interests else "none"
    gh = _github_context()
    projects = _projects_context()
    featured = _recently_featured(day)
    candidates = _backlog_candidates(_profile(interests, gh, projects), featured)
    all_library_ids = papers.library_ids()

    def count(sql: str, *args: Any) -> int:
        return int(c.execute(sql, args).fetchone()[0])

    ctx: dict[str, Any] = {
        "today": day.isoformat(),
        "new_since": (day - timedelta(days=NEW_WINDOW_DAYS)).isoformat(),
        "interests_source": source,
        "interests": interests,
        "projects": projects,
        "github": gh,
        "reading_now": _reading_now(day),
        "recently_done": _recently_done(day),
        "feedback": _recent_feedback(day),
        "recently_featured": list(featured),
        "backlog_candidates": candidates,
        "library_ids": _recent_library_ids(all_library_ids, day),
        "counts": {
            "backlog": count("SELECT count(*) FROM papers WHERE status = 'to_read'"),
            "reading": count("SELECT count(*) FROM papers WHERE status = 'reading'"),
            "done_last_7_days": count(
                "SELECT count(*) FROM papers WHERE status = 'done' AND finished_at >= ?",
                _day_start_utc(day - timedelta(days=7)),
            ),
            "library": len(all_library_ids),
        },
        "settings": {"new_count": s.brief_new_count, "skim_count": s.brief_skim_count},
    }
    return _fit_budget(ctx)


# ------------------------------------------------------------------------------------------------
# Agent
# ------------------------------------------------------------------------------------------------
def build_prompt(ctx: dict[str, Any]) -> str:
    """The brief agent's instructions plus the user's context."""
    day = Date.fromisoformat(ctx["today"])
    since = ctx["new_since"]
    skim_n, new_n = ctx["settings"]["skim_count"], ctx["settings"]["new_count"]
    tools = ",".join(claude_cli.alphaxiv_tool(t) for t in AGENT_TOOLS)
    context_json = json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))
    if new_n > 0:
        search_step = f"""2. Find genuinely new work. Make these calls in parallel, in a single turn:
   - discover_papers, at most 4 calls, covering the research projects, the highest-weight interests and the active repos (batch one or two related topics per call). keywords: 2-6 focused technical terms taken from the interests' or repos' keywords or the research projects' descriptions, spelled as written there; question: a short plain-English description of the new work they would want; prioritize: "recency"; difficulty: 5.
   - get_for_you_feed with limit 40. It returns ids only: an id that also appears in a discover result is a stronger candidate.
   - list_followed_researchers. If they follow researchers relevant to their interests, make one get_researcher_papers call for up to 8 of them (sort "recent", published_after "{since}").
   Ignore anything first published before {since} and every id in library_ids."""
        new_rule = (f"   - new: up to {new_n} new papers, best first, ranked by relevance to THIS researcher's interests "
                    "and projects, not by votes, views or hype. Fewer is fine; never pad the list with weak matches.")
    else:
        search_step = "2. Skip the search for new work: they turned new papers off, so make no search calls."
        new_rule = "   - new: leave it empty."
    return f"""You are the reading strategist for one ML researcher. Every morning you decide what they should read today. You know the field deeply and write like a sharp colleague who has read their notes and knows their projects, not like a newsletter.

Today is {day:%A} {day.isoformat()}. "New" means first published on or after {since}.

<context>
{context_json}
</context>

What the context holds:
- interests: their research interests (weight 0-1, higher = more central right now) with search keywords. interests_source "library_folders" means these were inferred from their alphaXiv folders.
- projects: their research projects (a paper in progress, an experiment line): name, description (goal, questions, current angle), linked repos, and titles of papers they collected for it. These are the strongest signal of what matters to them right now.
- github: what they are building right now (focus_summary + active repos); null when not connected.
- reading_now: papers they are partway through (days_in_progress). recently_done: finished in the last 14 days, with rating (1-5) and their notes.
- feedback: reactions to recent brief items. up/saved = more like this; down/dismissed = less like this.
- backlog_candidates: their to-read papers ranked by fit with interests and projects (score; higher is better), priority 0-3 (their own flag), folders. last_featured = already shown in a brief on that date.
- recently_featured: ids shown in the last {FEATURED_BRIEFS} briefs. library_ids: recent arXiv papers already in their library; never suggest these as new.

Procedure:
1. Load the alphaXiv tools with ONE ToolSearch call, query "select:{tools}".
{search_step}
3. Choose:
   - focus: ONE paper for a deep read today. Usually from backlog_candidates or reading_now; weigh fit with current projects and the top interests, their priority flag, and continuity with what they are reading now. Avoid recently featured papers unless one is still clearly the best choice. Occasionally an exceptional new paper can be the focus.
   - skim: {skim_n} quick reads (10 minutes each) from the backlog, different from the focus. Prefer papers that set up the focus or unblock a project.
{new_rule}
4. Read the focus and the top 2 new papers, all in parallel in one turn:
   - focus: get_paper_content (url "https://arxiv.org/abs/<id>"), which returns alphaXiv's report on the paper when one exists.
   - each of the top 2 new papers: answer_pdf_queries (paper "<id>") with 2-3 focused queries in ONE call: the core method, the main quantitative result, the limitations or caveats. New papers rarely have a report, and their full text is too large for you to read; this tool returns the relevant pages of the PDF.
   If a result is only a short preview that says the full output was saved to a file, you cannot open that file: call answer_pdf_queries for that paper instead.
   Write 2-4 concrete takeaways for each of these papers from what you read: the actual method, result, number or caveat they should look for while reading. Other items get 0-2 takeaways grounded in the abstract or snippet you saw (none if unsure). Never invent a number or detail you did not read.
5. nudges: up to 3 short, actionable observations the context supports: a reading_now paper stalled for more than {STALLED_DAYS} days (finish it or shelve it), backlog hygiene (backlog size vs papers finished this week, stale low-priority items), or a pattern in their feedback.
6. Return the brief with the StructuredOutput tool.

Writing rules:
- reason (1-2 sentences): why this paper, today, for this researcher. Name the research project, interest, repo or paper it connects to and what it adds, e.g. "extends the GRPO variance-reduction trick you're using in <repo>" or "the on-policy counterpart to <paper they just finished>". Never generic ("highly relevant", "important work", "state-of-the-art", "worth a read").
- paper_id: copy it exactly from the context or from a tool result's [ID=...]. Never write an id from memory. title: the paper's exact title as shown there.
- connects_to: research project names, interest labels and/or repo names exactly as written in the context. When a pick bears on one of their research projects, include that project's name.
- est_minutes: focus 30-90, skim 5-15, new 5-20.
- headline: one line of at most 90 characters naming today's theme (e.g. "Off-policy correction is back: three takes on stale rollouts"), never "Your daily brief".
- intro_md: 2-4 sentences of markdown on today's theme and how it connects to their current work.
- Write to the researcher in plain words: never mention context field names (reading_now, backlog_candidates, library_ids, score) or tool names.
- Some GitHub repos may be tools or sites rather than research; connect papers only to repos or projects where the link is real.
- Be efficient: parallel tool calls, about 15 tool calls in total.
"""


_ID_TITLE = re.compile(r"\[ID=([^\]\s]+)\]\s*\*\*(.+?)\*\*([^\n]*)")
_PUBLISHED = re.compile(r"Published (\d{4}-\d{2}-\d{2})(?: by ([^·\n]+))?")


def papers_in_tool_text(text: str | None) -> dict[str, dict[str, Any]]:
    """Papers listed in an alphaXiv tool result ("[ID=x] **Title** (...). Published D by Orgs · ...")."""
    out: dict[str, dict[str, Any]] = {}
    for m in _ID_TITLE.finditer(text or ""):
        pid = arxiv.normalize_arxiv_id(m.group(1)) or m.group(1)
        info: dict[str, Any] = {"title": " ".join(m.group(2).split())}
        pm = _PUBLISHED.search(m.group(3))
        if pm:
            info["published_date"] = pm.group(1)
            info["orgs"] = [o.strip() for o in (pm.group(2) or "").split(",") if o.strip()][:8]
        out.setdefault(pid, info)
    return out


def _result_text(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


class _AgentProgress:
    """on_event callback: turns the agent's tool calls into job progress lines."""

    def __init__(self, ctx: jobs.JobContext, titles: dict[str, str]):
        self.ctx = ctx
        self.titles = titles

    def __call__(self, ev: dict[str, Any]) -> None:
        blocks = (ev.get("message") or {}).get("content") or []
        if ev.get("type") == "user":
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    for pid, info in papers_in_tool_text(_result_text(b)).items():
                        self.titles.setdefault(pid, info["title"])
        elif ev.get("type") == "assistant":
            for b in blocks:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    msg = self.describe(b.get("name") or "", b.get("input") or {})
                    if msg:
                        self.ctx.progress(msg)

    def describe(self, name: str, args: dict[str, Any]) -> str | None:
        short = name.removeprefix(claude_cli.ALPHAXIV_PREFIX)
        if short == "discover_papers":
            q = args.get("question") or ", ".join(map(str, args.get("keywords") or []))
            return f"searching alphaXiv: {_line(q, 140)}"
        if short == "get_for_you_feed":
            return "checking your alphaXiv For You feed"
        if short == "get_hot_feed":
            return "checking what's trending on alphaXiv"
        if short == "list_followed_researchers":
            return "checking researchers you follow"
        if short == "get_researcher_papers":
            who = ", ".join(map(str, (args.get("researchers") or [])[:3]))
            return f"recent papers by {_line(who, 120)}" if who else "recent papers by researchers you follow"
        if short in ("get_paper_content", "answer_pdf_queries"):
            ref = str(args.get("url") or args.get("paper") or "")
            pid = arxiv.normalize_arxiv_id(ref)
            return f"reading {_line(self.titles.get(pid or '') or pid or ref or 'a paper', 140)}"
        if name == "ToolSearch":
            return "loading alphaXiv tools"
        if name == "StructuredOutput":
            return "writing the brief"
        return None


# ------------------------------------------------------------------------------------------------
# Validation
# ------------------------------------------------------------------------------------------------
@dataclass
class _Pick:
    section: str
    paper_id: str
    title: str
    reason: str
    takeaways: list[str]
    est_minutes: int | None
    connects_to: list[str]
    ok: bool = False
    meta: arxiv.ArxivMeta | None = None     # verified arXiv metadata for a paper not in the database yet
    seen: dict[str, Any] | None = None      # alphaXiv tool-result info (used when arXiv is unreachable)


def _raw_picks(structured: dict[str, Any]) -> list[_Pick]:
    out: list[_Pick] = []

    def add(section: str, item: Any) -> None:
        if not isinstance(item, dict):
            return
        pid = str(item.get("paper_id") or "").strip()
        title = _line(item.get("title"), 300)
        if not pid and not title:
            return
        out.append(_Pick(
            section=section, paper_id=pid, title=title,
            reason=_block(item.get("reason"), 1200),
            takeaways=_str_list(item.get("takeaways"), 6, 600),
            est_minutes=_minutes(item.get("est_minutes")),
            connects_to=_str_list(item.get("connects_to"), 5, 80),
        ))

    for section in SECTION_ORDER:
        value = structured.get(section)
        for item in value if isinstance(value, list) else [value]:
            add(section, item)
    return out


def _local_by_title(title: str) -> str | None:
    best: tuple[float, str] | None = None
    for r in db.conn().execute("SELECT id, title FROM papers"):
        score = arxiv.title_similarity(title, r["title"])
        if score >= 0.9 and (best is None or score > best[0]):
            best = (score, r["id"])
    return best[1] if best else None


def _verify(picks: list[_Pick], seen: dict[str, dict[str, Any]], notes: list[str],
            progress: Callable[[str], None]) -> None:
    """Resolve each pick to a real paper (sets .ok, .paper_id and .meta/.seen); never writes."""
    pending: list[_Pick] = []
    for p in picks:
        local = papers.resolve_paper_id(p.paper_id) if p.paper_id else None
        if local is None:
            pending.append(p)
            continue
        row = papers.get_paper(local) or {}
        stored = row.get("title") or ""
        if not p.title or stored in (row.get("id"), row.get("arxiv_id")) or titles_match(p.title, stored):
            p.paper_id, p.ok = local, True
            continue
        other = _local_by_title(p.title)
        if other:
            notes.append(f"{p.paper_id}: title belongs to {other}; using {other} for “{p.title}”")
            p.paper_id, p.ok = other, True
        else:
            notes.append(f"dropped {p.paper_id} “{p.title}”: the library paper with that id is “{stored}”")
    if not pending:
        return

    def accept(p: _Pick, meta: arxiv.ArxivMeta) -> None:
        local = papers.resolve_paper_id(meta.arxiv_id)
        p.paper_id, p.ok = local or meta.arxiv_id, True
        p.meta = None if local else meta
        p.seen = seen.get(meta.arxiv_id)

    ids = [aid for p in pending if (aid := arxiv.normalize_arxiv_id(p.paper_id))]
    metas: dict[str, arxiv.ArxivMeta] | None = {}
    if ids:
        progress(f"verifying {len(ids)} suggested paper{'s' * (len(ids) != 1)} on arXiv")
        try:
            metas = arxiv.fetch_metadata(ids)
        except arxiv.ArxivError as e:
            notes.append(f"arXiv unavailable ({e}); checking new papers against alphaXiv results instead")
            metas = None
    for p in pending:
        aid = arxiv.normalize_arxiv_id(p.paper_id)
        label = f"{p.paper_id or '(no id)'} “{p.title}”"
        if not p.title:
            notes.append(f"dropped {label}: no title to verify it with")
            continue
        if metas is None:  # arXiv down: accept only ids the agent really saw in an alphaXiv result
            info = seen.get(aid or "")
            if aid and info and titles_match(p.title, info["title"]):
                p.paper_id, p.ok, p.seen = aid, True, info
            else:
                notes.append(f"dropped {label}: could not verify it while arXiv is unavailable")
            continue
        meta = metas.get(aid) if aid else None
        if meta is not None and titles_match(p.title, meta.title):
            accept(p, meta)
            continue
        found = None
        try:
            found = arxiv.search_title(p.title)
        except arxiv.ArxivError as e:
            notes.append(f"arXiv title search failed for “{p.title}”: {e}")
        if found is not None:
            notes.append(f"recovered “{p.title}”: {p.paper_id or '(no id)'} → {found.arxiv_id}")
            accept(p, found)
        elif meta is not None:
            notes.append(f"dropped {label}: that id is “{meta.title}” and no paper with this title was found")
        else:
            notes.append(f"dropped {label}: unknown id and no arXiv paper with this title")


def _arrange(picks: list[_Pick], *, skim_count: int, new_count: int, day: Date, notes: list[str]) -> list[_Pick]:
    """Dedupe (first occurrence wins), apply section rules and counts; keeps the agent's order."""
    oldest_new = (day - timedelta(days=NEW_MAX_AGE_DAYS)).isoformat()
    valid: list[_Pick] = []
    used: set[str] = set()
    for p in picks:
        if not p.ok:
            continue
        if p.paper_id in used:
            notes.append(f"dropped duplicate {p.paper_id} from {p.section}")
            continue
        if p.section == "new":
            row = None if p.meta else papers.get_paper(p.paper_id)
            if row is not None and row["status"] != "inbox":
                notes.append(f"dropped {p.paper_id} from new: already in your library")
                continue
            published = (p.meta.published_date if p.meta else None) or (p.seen or {}).get("published_date") \
                or (row or {}).get("published_date")
            if published and published < oldest_new:
                notes.append(f"dropped {p.paper_id} from new: published {published}, not new")
                continue
        used.add(p.paper_id)
        valid.append(p)
    if not any(p.section == "focus" for p in valid):
        first_skim = next((p for p in valid if p.section == "skim"), None)
        if first_skim is not None:
            first_skim.section = "focus"
            notes.append(f"no usable focus paper; promoted {first_skim.paper_id} from skim")
    limits = {"focus": 1, "skim": skim_count, "new": new_count}
    counts = dict.fromkeys(SECTION_ORDER, 0)
    out: list[_Pick] = []
    for p in valid:
        if counts[p.section] >= limits[p.section]:
            notes.append(f"dropped {p.paper_id}: more than {limits[p.section]} {p.section} item(s)")
            continue
        counts[p.section] += 1
        out.append(p)
    return out


def _add_new_papers(picks: list[_Pick]) -> tuple[list[str], list[str]]:
    """Insert verified papers that aren't in the database yet (status 'inbox').

    Returns (created ids, ids still lacking arXiv metadata because arXiv was unreachable).
    """
    created: list[str] = []
    unenriched: list[str] = []
    for p in picks:
        if p.meta is not None:
            fields = {**papers.fields_from_meta(p.meta), "source": "brief"}
        elif p.seen is not None and not papers.get_paper(p.paper_id):
            fields = {"arxiv_id": p.paper_id, "title": p.seen["title"], "source": "brief",
                      "published_date": p.seen.get("published_date")}
        else:
            continue
        if p.seen and p.seen.get("orgs"):
            fields["orgs"] = p.seen["orgs"]
        pid, was_created = papers.upsert_paper(fields, origin="brief", status="inbox")
        p.paper_id = pid
        if was_created:
            created.append(pid)
            if p.meta is None:
                unenriched.append(pid)
    return created, unenriched


# ------------------------------------------------------------------------------------------------
# Fallback
# ------------------------------------------------------------------------------------------------
def _matching_labels(cand: dict[str, Any], interests: list[dict[str, Any]]) -> list[str]:
    text = f"{cand['title']} {cand['abstract']} {' '.join(cand.get('tags') or [])}".lower()
    hits = []
    for i in interests:
        terms = [k.lower() for k in i["keywords"]] or [i["label"].lower()]
        if any(t and t in text for t in terms):
            hits.append(i["label"])
    return hits[:2]


def _fallback(ctx: dict[str, Any]) -> tuple[list[_Pick], list[str]]:
    """Deterministic picks from the ranked backlog, plus rule-based nudges."""
    cands = ctx["backlog_candidates"]
    ordered = [c for c in cands if "last_featured" not in c] + [c for c in cands if "last_featured" in c]
    picks: list[_Pick] = []
    for n, cand in enumerate(ordered[: 1 + ctx["settings"]["skim_count"]]):
        section = "focus" if n == 0 else "skim"
        labels = _matching_labels(cand, ctx["interests"])
        parts = [f"Best backlog match for {' and '.join(labels)}" if labels else "Strong match for your interests"]
        if cand["priority"] >= 2:
            parts.append("you flagged it as high priority")
        if cand["folders"]:
            parts.append(f"in your {cand['folders'][0]} folder")
        row = papers.get_paper(cand["id"]) or {}
        picks.append(_Pick(
            section=section, paper_id=cand["id"], title=cand["title"], reason="; ".join(parts) + ".",
            takeaways=[], est_minutes=row.get("est_minutes") or DEFAULT_MINUTES[section], connects_to=labels, ok=True,
        ))
    nudges = [
        f"You started *{r['title']}* {r['days_in_progress']} days ago: finish it today or move it back to the backlog."
        for r in ctx["reading_now"] if (r["days_in_progress"] or 0) > STALLED_DAYS
    ][:2]
    counts = ctx["counts"]
    if counts["backlog"] >= 40 and counts["done_last_7_days"] == 0:
        nudges.append(f"{counts['backlog']} papers wait in your backlog and none were finished this week; "
                      "archive a few you'll never get to.")
    return picks, nudges


# ------------------------------------------------------------------------------------------------
# Storage and reads
# ------------------------------------------------------------------------------------------------
def _brief_row(date: str) -> Any:
    return db.conn().execute("SELECT * FROM briefs WHERE date = ?", (date,)).fetchone()


def _effective_status(row: Any) -> tuple[str, str | None]:
    """A 'running' brief whose job is gone or finished was interrupted (e.g. by a restart)."""
    if row["status"] != "running":
        return row["status"], row["error"]
    job = jobs.get_job(row["job_id"]) if row["job_id"] else None
    if job is None or job["status"] in ("succeeded", "failed"):
        return "failed", row["error"] or "brief generation was interrupted; generate it again"
    return "running", row["error"]


def _items_for(brief_id: int) -> list[BriefItem]:
    rows = db.conn().execute(
        "SELECT * FROM brief_items WHERE brief_id = ? AND replaced_at IS NULL "
        "ORDER BY CASE section WHEN 'focus' THEN 0 WHEN 'skim' THEN 1 ELSE 2 END, rank, id",
        (brief_id,),
    ).fetchall()
    summaries = papers.get_summaries([r["paper_id"] for r in rows])
    return [_item_model(r, summaries[r["paper_id"]]) for r in rows if r["paper_id"] in summaries]


def _item_model(r: Any, paper: Any) -> BriefItem:
    return BriefItem(
        id=r["id"], section=r["section"], rank=r["rank"], reason=r["reason"],
        takeaways=db.loads(r["takeaways"], []) or [], connects_to=db.loads(r["connects_to"], []) or [],
        est_minutes=r["est_minutes"], feedback=r["feedback"], paper=paper,
    )


def _brief_model(row: Any) -> Brief:
    status, error = _effective_status(row)
    return Brief(
        id=row["id"], date=row["date"], status=status, kind=row["kind"], headline=row["headline"],
        intro_md=row["intro_md"], nudges=db.loads(row["nudges"], []) or [], items=_items_for(row["id"]),
        model=row["model"], error=error, cost_usd=row["cost_usd"], duration_ms=row["duration_ms"],
        job_id=row["job_id"], created_at=row["created_at"], finished_at=row["finished_at"],
    )


def get_brief(date: str) -> Brief | None:
    row = _brief_row(date)
    return _brief_model(row) if row else None


def list_briefs(limit: int = 30) -> list[BriefSummary]:
    rows = db.conn().execute(
        "SELECT b.*, (SELECT count(*) FROM brief_items bi WHERE bi.brief_id = b.id AND bi.replaced_at IS NULL) "
        "AS item_count "
        "FROM briefs b ORDER BY b.date DESC LIMIT ?",
        (max(1, int(limit)),),
    ).fetchall()
    out = []
    for r in rows:
        status, _ = _effective_status(r)
        out.append(BriefSummary(id=r["id"], date=r["date"], status=status, kind=r["kind"], headline=r["headline"],
                                item_count=r["item_count"], created_at=r["created_at"]))
    return out


def _begin(date: str, job_id: int) -> int:
    """Turn the brief for `date` into a fresh 'running' brief (creating the row if needed).

    Items the user gave feedback on are kept as history: hidden from the brief (replaced_at), still read
    as learning signals and shown in the paper's brief mentions. The other items are deleted, and so are
    the suggestions only the old brief made that nobody acted on: source 'brief', still in the inbox,
    untouched (no notes, tags, priority, Q&A, project, or event beyond being added), and mentioned by no
    other brief item.
    """
    now = db.now_iso()
    with db.transaction() as c:
        row = c.execute("SELECT id FROM briefs WHERE date = ?", (date,)).fetchone()
        if row is None:
            cur = c.execute(
                "INSERT INTO briefs(date, status, kind, job_id, created_at) VALUES (?, 'running', 'ai', ?, ?)",
                (date, job_id, now),
            )
            return int(cur.lastrowid)
        brief_id = int(row["id"])
        c.execute("UPDATE brief_items SET replaced_at = ? WHERE brief_id = ? AND feedback IS NOT NULL "
                  "AND replaced_at IS NULL", (now, brief_id))
        old_ids = [r["paper_id"] for r in c.execute(
            "SELECT paper_id FROM brief_items WHERE brief_id = ? AND feedback IS NULL", (brief_id,))]
        c.execute("DELETE FROM brief_items WHERE brief_id = ? AND feedback IS NULL", (brief_id,))
        for pid in old_ids:
            c.execute(
                "DELETE FROM papers WHERE id = ? AND status = 'inbox' AND source = 'brief' AND notes = '' "
                "AND tags = '[]' AND priority = 0 AND rating IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM brief_items WHERE paper_id = papers.id) "
                "AND NOT EXISTS (SELECT 1 FROM paper_qa WHERE paper_id = papers.id) "
                "AND NOT EXISTS (SELECT 1 FROM project_papers WHERE paper_id = papers.id) "
                "AND NOT EXISTS (SELECT 1 FROM paper_events WHERE paper_id = papers.id AND kind != 'added')",
                (pid,),
            )
        c.execute(
            "UPDATE briefs SET status = 'running', kind = 'ai', model = NULL, headline = NULL, intro_md = NULL, "
            "nudges = '[]', content = NULL, markdown = NULL, error = NULL, cost_usd = NULL, duration_ms = NULL, "
            "job_id = ?, created_at = ?, finished_at = NULL WHERE id = ?",
            (job_id, now, brief_id),
        )
        return brief_id


def _save(brief_id: int, picks: list[_Pick], **cols: Any) -> Brief:
    """Store the items and the brief's columns (status, kind, headline, ...), then its markdown.

    A pick whose paper has a feedback item kept from the replaced version of this brief reuses that row,
    so the user's reaction to the paper stays on its card.
    """
    with db.transaction() as c:
        c.execute("DELETE FROM brief_items WHERE brief_id = ? AND replaced_at IS NULL", (brief_id,))
        kept = {r["paper_id"]: r["id"] for r in c.execute(
            "SELECT id, paper_id FROM brief_items WHERE brief_id = ? AND replaced_at IS NOT NULL ORDER BY id",
            (brief_id,))}
        ranks = dict.fromkeys(SECTION_ORDER, 0)
        for p in sorted(picks, key=lambda p: SECTION_ORDER.index(p.section)):
            ranks[p.section] += 1
            values = (p.section, ranks[p.section], p.reason, db.dumps(p.takeaways), db.dumps(p.connects_to),
                      p.est_minutes or DEFAULT_MINUTES[p.section])
            if p.paper_id in kept:
                c.execute(
                    "UPDATE brief_items SET section = ?, rank = ?, reason = ?, takeaways = ?, connects_to = ?, "
                    "est_minutes = ?, replaced_at = NULL WHERE id = ?",
                    (*values, kept.pop(p.paper_id)),
                )
                continue
            c.execute(
                "INSERT INTO brief_items(brief_id, paper_id, section, rank, reason, takeaways, connects_to, "
                "est_minutes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (brief_id, p.paper_id, *values),
            )
        cols = {**cols, "finished_at": db.now_iso()}
        if "nudges" in cols:
            cols["nudges"] = db.dumps(cols["nudges"])
        c.execute(f"UPDATE briefs SET {', '.join(f'{k} = ?' for k in cols)} WHERE id = ?", (*cols.values(), brief_id))
        row = c.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
    brief = _brief_model(row)
    db.conn().execute("UPDATE briefs SET markdown = ? WHERE id = ?", (render_markdown(brief), brief_id))
    return brief


def _fail(brief_id: int, error: str) -> None:
    db.conn().execute(
        "UPDATE briefs SET status = 'failed', error = ?, finished_at = ? WHERE id = ?",
        (_line(error, 500), db.now_iso(), brief_id),
    )


# ------------------------------------------------------------------------------------------------
# Feedback
# ------------------------------------------------------------------------------------------------
def _set_status_local(paper_id: str, from_status: str, to_status: str) -> None:
    """Status change that is not pushed to alphaXiv (for papers that were never there)."""
    now = db.now_iso()
    with db.transaction() as c:
        cur = c.execute(
            "UPDATE papers SET status = ?, status_changed_at = ?, updated_at = ? WHERE id = ? AND status = ?",
            (to_status, now, now, paper_id, from_status),
        )
        if cur.rowcount:
            papers.record_event(paper_id, "status", from_status, to_status, "ui")


def _change_status(paper: dict[str, Any], to_status: str, *, push: bool) -> None:
    """papers.set_status (pushed to alphaXiv when two-way sync is on) or a local-only change."""
    if push or paper["in_alphaxiv"]:
        papers.set_status(paper["id"], to_status, origin="ui")
    else:
        _set_status_local(paper["id"], paper["status"], to_status)


def set_feedback(item_id: int, feedback: Feedback | None) -> BriefItem:
    """Record feedback on a brief item (None clears it).

    'saved' accepts an inbox paper into the backlog (to_read, pushed to alphaXiv); 'dismissed' archives
    an inbox paper. Switching from 'dismissed' to 'saved' (or clearing 'dismissed') undoes the archive;
    switching from 'saved' to 'dismissed' archives the saved paper. 'up'/'down' only record a signal.
    Raises LookupError for an unknown item, ValueError for an invalid value.
    """
    if feedback is not None and feedback not in FEEDBACK_VALUES:
        raise ValueError(f"invalid feedback {feedback!r}")
    c = db.conn()
    row = c.execute("SELECT * FROM brief_items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise LookupError(f"brief item not found: {item_id}")
    old = row["feedback"]
    pid = row["paper_id"]
    if old != feedback:
        with db.transaction() as tx:
            tx.execute("UPDATE brief_items SET feedback = ?, feedback_at = ? WHERE id = ?",
                       (feedback, db.now_iso() if feedback else None, item_id))
            papers.record_event(pid, "feedback", old, feedback, "ui")
        paper = papers.get_paper(pid)
        if paper is not None:
            status = paper["status"]
            undo_dismiss = old == "dismissed" and status == "archived"
            undo_save = old == "saved" and status == "to_read"
            if feedback == "saved" and (status == "inbox" or undo_dismiss):
                _change_status(paper, "to_read", push=True)
            elif feedback == "dismissed" and status == "inbox":
                _change_status(paper, "archived", push=False)   # it was never on alphaXiv
            elif feedback == "dismissed" and undo_save:
                _change_status(paper, "archived", push=True)    # supersedes / reverts the save push
            elif feedback in (None, "up", "down") and undo_dismiss:
                _change_status(paper, "inbox", push=False)
    row = c.execute("SELECT * FROM brief_items WHERE id = ?", (item_id,)).fetchone()
    summary = papers.get_summaries([pid]).get(pid)
    if summary is None:
        raise LookupError(f"paper not found: {pid}")
    return _item_model(row, summary)


# ------------------------------------------------------------------------------------------------
# Rendering
# ------------------------------------------------------------------------------------------------
def _md_link_text(s: str) -> str:
    return s.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def render_markdown(brief: Brief) -> str:
    """The brief as Markdown (feed / export): headline, intro, sections with links, nudges."""
    day = Date.fromisoformat(brief.date)
    out = [f"# {brief.headline or f'Reading brief for {brief.date}'}", "", f"*{day:%A, %B} {day.day}, {day.year}*"]
    if brief.kind == "fallback":
        out += ["", "> Assembled from your backlog without the AI writer"
                + (f" ({_line(brief.error, 200)})." if brief.error else ".")]
    elif brief.status == "ready" and brief.error:
        out += ["", f"> **Incomplete brief:** {_line(brief.error, 300)}"]
    if brief.status == "failed":
        out += ["", f"> This brief could not be generated: {_line(brief.error, 300)}"]
    if brief.intro_md:
        out += ["", brief.intro_md.strip()]
    for section in SECTION_ORDER:
        items = [i for i in brief.items if i.section == section]
        if not items:
            continue
        out += ["", f"## {SECTION_TITLES[section]}"]
        for it in items:
            p = it.paper
            title = _md_link_text(p.title)
            out += ["", f"### [{title}]({p.url})" if p.url else f"### {title}"]
            meta = []
            if p.authors:
                meta.append(", ".join(p.authors[:3]) + (" et al." if len(p.authors) > 3 else ""))
            if p.published_date:
                meta.append(p.published_date)
            if it.est_minutes:
                meta.append(f"~{it.est_minutes} min")
            if meta:
                out += ["", "*" + " · ".join(meta) + "*"]
            if it.reason:
                out += ["", it.reason.strip()]
            if it.takeaways:
                out += [""] + [f"- {t}" for t in it.takeaways]
            if it.connects_to:
                out += ["", f"Connects to: {', '.join(it.connects_to)}"]
    if brief.nudges:
        out += ["", "## Nudges", ""] + [f"- {n}" for n in brief.nudges]
    return "\n".join(out).strip() + "\n"


def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
    el = ET.SubElement(parent, f"{{{ATOM_NS}}}{tag}", attrs)
    if text is not None:
        el.text = text
    return el


def render_atom(briefs: list[Brief], base_url: str) -> str:
    """An Atom 1.0 feed with one entry per brief (content: the rendered markdown as HTML)."""
    base = base_url.rstrip("/")
    md = MarkdownIt("commonmark", {"html": False})   # model-written text never becomes raw HTML
    ET.register_namespace("", ATOM_NS)
    feed = ET.Element(f"{{{ATOM_NS}}}feed")
    _sub(feed, "id", FEED_ID)
    _sub(feed, "title", "Research Assist: daily reading briefs")
    stamps = [b.finished_at or b.created_at for b in briefs]
    _sub(feed, "updated", max(stamps) if stamps else db.now_iso())
    _sub(feed, "link", rel="self", type="application/atom+xml", href=f"{base}/feed/briefs.atom")
    _sub(feed, "link", rel="alternate", type="text/html", href=f"{base}/")
    _sub(_sub(feed, "author"), "name", "Research Assist")
    _sub(feed, "generator", "Research Assist", version=__version__)
    for b in briefs:
        entry = _sub(feed, "entry")
        _sub(entry, "id", f"tag:research-assist,{b.date}:brief")
        _sub(entry, "title", b.headline or f"Reading brief for {b.date}")
        _sub(entry, "updated", b.finished_at or b.created_at)
        _sub(entry, "published", b.created_at)
        _sub(entry, "link", rel="alternate", type="text/html", href=f"{base}/brief/{b.date}")
        _sub(entry, "content", md.render(render_markdown(b)), type="html")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(feed, encoding="unicode") + "\n"


def feed_briefs(limit: int = FEED_ENTRIES) -> list[Brief]:
    """The latest ready briefs, newest first (for the Atom feed)."""
    rows = db.conn().execute(
        "SELECT * FROM briefs WHERE status = 'ready' ORDER BY date DESC LIMIT ?", (limit,)
    ).fetchall()
    return [_brief_model(r) for r in rows]


# ------------------------------------------------------------------------------------------------
# Job
# ------------------------------------------------------------------------------------------------
def _ensure_library(ctx: jobs.JobContext) -> None:
    if jobs.last_job("alphaxiv_sync", status="succeeded") is not None:
        return
    if db.conn().execute("SELECT 1 FROM papers LIMIT 1").fetchone() is not None:
        return
    if "alphaxiv_sync" not in jobs.registered_kinds() or not claude_cli.can_run():
        return
    ctx.progress("library is empty: syncing alphaXiv first")
    job = jobs.run_now("alphaxiv_sync", trigger="chain")
    if job.get("status") != "succeeded":
        ctx.log(f"alphaXiv sync failed: {job.get('error')}")


def _ensure_interests(ctx: jobs.JobContext) -> None:
    try:
        from . import interests as interests_mod

        seeded = interests_mod.ensure_seeded()
        if seeded:
            ctx.log(f"seeded {seeded} research interests from the library")
    except Exception as e:  # noqa: BLE001 - fall back to a library-derived profile
        ctx.log(f"could not seed interests ({type(e).__name__}: {e}); using the library as the profile")


def _short_error(err: str | None) -> str:
    return _line((err or "unknown error").split(" (stderr:")[0], 300)


def _run_agent(ctx: jobs.JobContext, context: dict[str, Any], model: str
               ) -> tuple[claude_cli.ClaudeRun | None, str | None]:
    """(run, error); error is set when no usable structured output came back."""
    titles = {c["id"]: c["title"] for c in context["backlog_candidates"]}
    titles.update({r["id"]: r["title"] for r in context["reading_now"]})
    ctx.progress(f"asking {model} to plan today's reading (takes a few minutes)")
    try:
        run = claude_cli.run_claude(
            build_prompt(context),
            model=model,
            allowed_tools=[claude_cli.alphaxiv_tool(t) for t in AGENT_TOOLS],
            json_schema=OUTPUT_SCHEMA,
            max_turns=AGENT_MAX_TURNS,
            timeout_s=AGENT_TIMEOUT_S,
            effort=AGENT_EFFORT,
            max_budget_usd=AGENT_MAX_BUDGET_USD,
            on_event=_AgentProgress(ctx, titles),
        )
    except claude_cli.ClaudeError as e:
        ctx.log(f"agent run failed: {e}")
        return None, _short_error(str(e))
    ctx.log(f"agent finished: ok={run.ok} turns={run.num_turns} cost=${run.cost_usd or 0:.3f} "
            f"tool calls={len(run.tool_calls)}")
    if claude_cli.alphaxiv_connected(run) is False:
        ctx.log(f"alphaXiv connector was not connected in this run: {_connector_status(run)}")
    if not run.ok:
        ctx.log(f"agent error: {run.error}")
        return run, _short_error(run.error)
    if not isinstance(run.structured, dict):
        return run, "the agent returned no structured brief"
    return run, None


def _connector_status(run: claude_cli.ClaudeRun) -> str:
    return next((s for name, s in run.mcp_status.items() if "alphaxiv" in name.lower()), "") or "unknown"


def _search_warning(run: claude_cli.ClaudeRun) -> str | None:
    """Why no new papers were searched in this run, or None when at least one alphaXiv search succeeded."""
    searched = any(
        t.name.startswith(claude_cli.ALPHAXIV_PREFIX) and t.short_name in SEARCH_TOOLS
        and not t.is_error and t.result_text is not None
        for t in run.tool_calls
    )
    if searched:
        return None
    if claude_cli.alphaxiv_connected(run) is False:
        return (f"alphaXiv was not connected for this run (status: {_connector_status(run)}), so no new papers "
                "were searched. Reconnect the alphaXiv connector for the account the agent harness is signed in "
                "to (claude.ai → Settings → Connectors → alphaXiv), then regenerate.")
    return "No alphaXiv search succeeded in this run, so no new papers were searched. Regenerate to try again."


def _result(brief_id: int, date: str, kind: str, items: int, **extra: Any) -> dict[str, Any]:
    return {"brief_id": brief_id, "date": date, "kind": kind, "items": items, **extra}


@jobs.job("brief", "Write the daily reading brief")
def run_brief(ctx: jobs.JobContext) -> dict[str, Any]:
    date = parse_date(ctx.args.get("date")).isoformat()
    force = bool(ctx.args.get("force"))
    row = _brief_row(date)
    if row is not None and row["status"] == "ready" and not force:
        n = db.conn().execute("SELECT count(*) FROM brief_items WHERE brief_id = ? AND replaced_at IS NULL",
                              (row["id"],)).fetchone()[0]
        ctx.progress(f"the brief for {date} is already ready")
        return _result(row["id"], date, row["kind"], n, existing=True)
    brief_id = _begin(date, ctx.job_id)
    try:
        return _generate(ctx, brief_id, date)
    except Exception as e:
        _fail(brief_id, f"{e}" if isinstance(e, BriefError) else f"{type(e).__name__}: {e}")
        raise


def _generate(ctx: jobs.JobContext, brief_id: int, date: str) -> dict[str, Any]:
    started = time.monotonic()
    settings = db.get_settings()
    _ensure_library(ctx)
    _ensure_interests(ctx)
    ctx.progress("gathering your reading context")
    context = build_context(date)
    backlog = context["backlog_candidates"]
    ctx.progress(
        f"context: {len(context['interests'])} interests, {len(context['projects'])} research projects, "
        f"{len((context['github'] or {}).get('projects', []))} GitHub repos, {len(backlog)} backlog candidates, "
        f"{len(context['reading_now'])} in progress"
    )
    if not context["interests"] and not context["projects"] and not context["github"] and not backlog \
            and not context["reading_now"]:
        raise BriefError("nothing to base a brief on yet: sync your alphaXiv library or add research interests")

    state, detail = claude_cli.connection_state()
    if state in ("missing", "signed_out"):
        # No agent to ask: go straight to the backlog brief instead of a run that can only fail.
        run, error = None, ("the harness isn't signed in (Settings → Connections → Agent harness)"
                            if state == "signed_out" else "the harness isn't installed on this server"
                            ) + ", so no new papers were searched"
        ctx.log(f"skipping the AI writer: {detail}")
    else:
        run, error = _run_agent(ctx, context, settings.brief_model)
    picks: list[_Pick] = []
    created: list[str] = []
    unenriched: list[str] = []
    if error is None and run is not None:
        notes: list[str] = []
        seen: dict[str, dict[str, Any]] = {}
        for call in run.tool_calls:
            for pid, info in papers_in_tool_text(call.result_text).items():
                seen.setdefault(pid, info)
        picks = _raw_picks(run.structured)
        _verify(picks, seen, notes, ctx.progress)
        picks = _arrange(picks, skim_count=settings.brief_skim_count, new_count=settings.brief_new_count,
                         day=Date.fromisoformat(date), notes=notes)
        for n in notes:
            ctx.log(n)
        if picks:
            created, unenriched = _add_new_papers(picks)
        else:
            error = "none of the agent's picks could be verified"

    if picks and run is not None:
        s = run.structured
        nudges = _str_list(s.get("nudges"), 3, 600)
        # with new papers turned off (brief_new_count 0) there was nothing to search for
        warning = _search_warning(run) if settings.brief_new_count > 0 else None
        if warning:
            ctx.log(f"brief saved with a warning: {warning}")
        brief = _save(
            brief_id, picks, status="ready", kind="ai", error=warning,
            headline=_line(s.get("headline"), 200) or f"Reading brief for {date}",
            intro_md=_block(s.get("intro_md"), 2000), nudges=nudges, content=db.dumps(s),
            model=settings.brief_model, cost_usd=run.cost_usd,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
        if unenriched:
            ctx.chain("enrich", {"paper_ids": unenriched})   # enrich chains 'embed' itself
        if len(created) > len(unenriched):
            ctx.chain("embed", {"paper_ids": [p for p in created if p not in unenriched]})
        counts = {sec: sum(1 for i in brief.items if i.section == sec) for sec in SECTION_ORDER}
        ctx.progress(f"brief ready: {counts['focus']} focus, {counts['skim']} quick reads, {counts['new']} new "
                     f"({len(created)} added to your inbox)" + ("; no new papers were searched" if warning else ""))
        return _result(brief_id, date, "ai", len(brief.items), added=created,
                       **({"warning": warning} if warning else {}))

    ctx.progress(f"AI brief unavailable ({error}); building a backlog brief instead")
    picks, nudges = _fallback(context)
    if not picks:
        raise BriefError(f"{error}; and the backlog is empty, so there is nothing to fall back on")
    day = Date.fromisoformat(date)
    brief = _save(
        brief_id, picks, status="ready", kind="fallback", error=error,
        headline=f"Backlog picks for {day:%A, %B} {day.day}",
        intro_md="Today's brief comes straight from your backlog, ranked by fit with your current interests "
                 "and projects. No new papers were searched for.",
        nudges=nudges, content=None, model=settings.brief_model if run is not None else None,
        cost_usd=run.cost_usd if run is not None else None,
        duration_ms=int((time.monotonic() - started) * 1000),
    )
    ctx.progress(f"backlog brief ready with {len(brief.items)} papers")
    return _result(brief_id, date, "fallback", len(brief.items), error=error)
