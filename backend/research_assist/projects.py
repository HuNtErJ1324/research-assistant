"""Research projects: CRUD, linked GitHub repositories, papers (cite / related), .bib export, suggestions.

A project groups papers under a role: ``cite`` (in, or going into, the bibliography) or ``related``
(relevant reading). Every change to a project's papers is reported to the Zotero sync through
``zotero.on_project_paper_changed(project_id, paper_id, role | None)`` when that hook exists; the hook can
never fail the caller. Changes that come *from* Zotero (origin='zotero') don't call it back.

Linked repositories are "owner/repo" names (any github.com URL form is accepted and normalised). When
GitHub is connected a repo is checked with ``GET /repos/{owner}/{repo}`` first; the GitHub refresh then
keeps every repo linked to an active project in ``github_projects`` (see github.py).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from typing import Any

from . import bibtex, db, importer, papers, search
from .models import (
    ImportRequest,
    ImportResult,
    PaperProjectRef,
    Project,
    ProjectCreate,
    ProjectImportRequest,
    ProjectPaper,
    ProjectPaperPatch,
    ProjectPatch,
    ProjectRepo,
    ProjectSummary,
    SearchHit,
    ZoteroCollectionRef,
)

log = logging.getLogger(__name__)

STATUSES = ("active", "paused", "archived")
ROLES = ("cite", "related")
SLUG_MAX = 60
SUGGESTION_STATUSES = ("inbox", "to_read", "reading", "done")
PROFILE_TITLES = 30          # most recent project papers used in the suggestion profile

_OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
_REPO = r"[A-Za-z0-9._-]{1,100}"
_PLAIN_REPO = re.compile(rf"^({_OWNER})/({_REPO})$")
_GITHUB_URL = re.compile(
    rf"^(?:(?:https?|git|ssh)://)?(?:[\w.-]+@)?(?:www\.)?github\.com[/:]({_OWNER})/({_REPO})(?:[/?#].*)?$", re.IGNORECASE
)


class RepoNotFound(ValueError):
    """GitHub says the repository doesn't exist (or the connected account can't see it)."""


# ------------------------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------------------------
def slugify(name: str) -> str:
    """URL/file-safe slug from a project name ("RL for Reasoning!" → "rl-for-reasoning")."""
    s = re.sub(r"[^a-z0-9]+", "-", bibtex.ascii_fold(name).lower()).strip("-")
    return s[:SLUG_MAX].rstrip("-") or "project"


def _unique_slug(c: sqlite3.Connection, name: str, exclude_id: int | None = None) -> str:
    base = slugify(name)
    taken = {r["slug"] for r in c.execute(
        "SELECT slug FROM projects WHERE (slug = ? OR slug LIKE ?) AND id IS NOT ?", (base, f"{base}-%", exclude_id)
    )}
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def normalize_repo(text: str) -> str:
    """"owner/repo" from "owner/repo", any github.com URL (https, www, .git, /tree/..., git@github.com:...).

    Raises ValueError with a user-facing message otherwise.
    """
    s = (text or "").strip().strip("<>\"'`")
    m = _PLAIN_REPO.match(s) or _GITHUB_URL.match(s)
    if m is None:
        raise ValueError(f"not a GitHub repository: {text.strip()!r}; give owner/repo or a github.com URL")
    owner, repo = m.group(1), re.sub(r"\.git$", "", m.group(2), flags=re.IGNORECASE)
    if repo in ("", ".", "..") or owner.lower() in ("orgs", "settings", "topics", "marketplace", "features"):
        raise ValueError(f"not a GitHub repository: {text.strip()!r}; give owner/repo or a github.com URL")
    return f"{owner}/{repo}"


def validate_repo(full_name: str) -> str:
    """Canonical "owner/repo". When GitHub is connected, GET /repos/{full} must succeed (RepoNotFound on
    404); if GitHub can't be reached or the token fails, the name is accepted as given (logged)."""
    from . import github

    if not github.is_connected():
        return full_name
    token = github.get_token()
    if not token:
        return full_name
    try:
        with github._client(token) as c:
            r = github._get(c, f"/repos/{full_name}")
    except github.GithubError as e:
        log.warning("could not validate %s against GitHub (%s); accepting it", full_name, e)
        return full_name
    if r.status_code == 404:
        raise RepoNotFound(
            f"GitHub has no repository {full_name} (or the connected GitHub account can't see it); "
            "check the owner/name, or connect an account with access"
        )
    if r.status_code != 200:
        log.warning("GitHub /repos/%s returned HTTP %s; accepting it", full_name, r.status_code)
        return full_name
    try:
        name = r.json().get("full_name")
    except (ValueError, AttributeError):
        name = None
    return name if isinstance(name, str) and _PLAIN_REPO.match(name) else full_name


def _notify_zotero(project_id: int, paper_id: str, role: str | None) -> None:
    """Tell the Zotero sync about a membership change (role None = removed). Never raises."""
    try:
        from . import zotero

        hook = getattr(zotero, "on_project_paper_changed", None)
        if hook is not None:
            hook(project_id, paper_id, role)
    except Exception as e:  # noqa: BLE001 - Zotero sync must never break project edits
        log.warning("zotero hook failed for project %s / %s: %s", project_id, paper_id, e)


def _check_status(status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"invalid project status {status!r}; expected one of {list(STATUSES)}")


def _touch(c: sqlite3.Connection, project_id: int) -> None:
    c.execute("UPDATE projects SET updated_at = ? WHERE id = ?", (db.now_iso(), project_id))


def _require(c: sqlite3.Connection, project_id: int) -> sqlite3.Row:
    row = c.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        raise LookupError(f"project not found: {project_id}")
    return row


# ------------------------------------------------------------------------------------------------
# Reads
# ------------------------------------------------------------------------------------------------
_SUMMARY_SQL = """
SELECT p.*,
  (SELECT count(*) FROM project_papers pp WHERE pp.project_id = p.id) AS paper_count,
  (SELECT count(*) FROM project_papers pp WHERE pp.project_id = p.id AND pp.role = 'cite') AS cite_count,
  (SELECT count(*) FROM project_repos pr WHERE pr.project_id = p.id) AS repo_count,
  zc.name AS zotero_collection_name
FROM projects p LEFT JOIN zotero_collections zc ON zc.key = p.zotero_collection_key
"""


def _summary(r: sqlite3.Row) -> ProjectSummary:
    zkey = r["zotero_collection_key"]
    return ProjectSummary(
        id=r["id"], name=r["name"], slug=r["slug"], description=r["description"] or "", status=r["status"],
        use_in_brief=bool(r["use_in_brief"]), paper_count=r["paper_count"], cite_count=r["cite_count"],
        repo_count=r["repo_count"],
        zotero_collection=ZoteroCollectionRef(key=zkey, name=r["zotero_collection_name"] or r["name"]) if zkey else None,
        created_at=r["created_at"], updated_at=r["updated_at"],
    )


def list_projects(status: str | None = None) -> list[ProjectSummary]:
    """Projects (optionally with one status): active first, then most recently updated."""
    where, params = "", []
    if status:
        _check_status(status)
        where, params = "WHERE p.status = ?", [status]
    rows = db.conn().execute(
        f"{_SUMMARY_SQL} {where} ORDER BY (p.status != 'active'), p.updated_at DESC, p.id DESC", params
    ).fetchall()
    return [_summary(r) for r in rows]


def _repos(project_id: int) -> list[ProjectRepo]:
    rows = db.conn().execute(
        "SELECT pr.full_name AS linked, gp.* FROM project_repos pr "
        "LEFT JOIN github_projects gp ON lower(gp.full_name) = lower(pr.full_name) "
        "WHERE pr.project_id = ? ORDER BY pr.added_at, pr.rowid",
        (project_id,),
    ).fetchall()
    out = []
    for r in rows:
        tracked = r["html_url"] is not None
        out.append(ProjectRepo(
            full_name=r["full_name"] if tracked else r["linked"],
            html_url=r["html_url"] or f"https://github.com/{r['linked']}",
            description=(r["description"] or "") if tracked else "",
            language=r["language"] if tracked else None,
            private=bool(r["private"]) if tracked else False,
            summary=r["summary"] if tracked else None,
            last_activity_at=(r["last_activity_at"] or r["pushed_at"]) if tracked else None,
            tracked=tracked,
        ))
    return out


def _papers(project_id: int) -> list[ProjectPaper]:
    rows = db.conn().execute(
        "SELECT pp.paper_id, pp.role, pp.note, pp.added_at, p.cite_key FROM project_papers pp "
        "JOIN papers p ON p.id = pp.paper_id WHERE pp.project_id = ? "
        "ORDER BY (pp.role != 'cite'), pp.added_at DESC, pp.rowid DESC",
        (project_id,),
    ).fetchall()
    keys = {r["paper_id"]: r["cite_key"] for r in rows}
    for pid, key in keys.items():   # keys for papers added elsewhere (e.g. Zotero) so \cite{} copies work
        if not key:
            try:
                keys[pid] = bibtex.ensure_cite_key(pid)
            except LookupError:
                pass
    summaries = papers.get_summaries([r["paper_id"] for r in rows])
    out = []
    for r in rows:
        s = summaries.get(r["paper_id"])
        if s is None:
            continue
        if keys[r["paper_id"]] and s.cite_key != keys[r["paper_id"]]:
            s = s.model_copy(update={"cite_key": keys[r["paper_id"]]})
        out.append(ProjectPaper(paper=s, role=r["role"], note=r["note"] or "", added_at=r["added_at"],
                                cite_key=keys[r["paper_id"]]))
    return out


def get_project(project_id: int) -> Project:
    """The project with its repos and papers. Raises LookupError."""
    row = db.conn().execute(f"{_SUMMARY_SQL} WHERE p.id = ?", (project_id,)).fetchone()
    if row is None:
        raise LookupError(f"project not found: {project_id}")
    from . import documents

    return Project(**_summary(row).model_dump(), repos=_repos(project_id), papers=_papers(project_id),
                   documents=documents.for_project(project_id))


def paper_projects(paper_id: str) -> list[PaperProjectRef]:
    """Projects a paper belongs to (active first, then by name)."""
    rows = db.conn().execute(
        "SELECT p.id, p.name, pp.role FROM project_papers pp JOIN projects p ON p.id = pp.project_id "
        "WHERE pp.paper_id = ? ORDER BY (p.status != 'active'), p.name COLLATE NOCASE, p.id",
        (paper_id,),
    ).fetchall()
    return [PaperProjectRef(id=r["id"], name=r["name"], role=r["role"]) for r in rows]


def linked_repos(active_only: bool = True) -> list[str]:
    """Distinct "owner/repo" names linked to (active) projects."""
    sql = "SELECT DISTINCT pr.full_name FROM project_repos pr JOIN projects p ON p.id = pr.project_id"
    if active_only:
        sql += " WHERE p.status = 'active'"
    names: dict[str, str] = {}
    for r in db.conn().execute(sql + " ORDER BY pr.full_name"):
        names.setdefault(r["full_name"].lower(), r["full_name"])
    return list(names.values())


# ------------------------------------------------------------------------------------------------
# Project CRUD
# ------------------------------------------------------------------------------------------------
def create_project(req: ProjectCreate) -> Project:
    """Create a project (repos validated first). Raises ValueError / RepoNotFound for a bad repo."""
    _check_status(req.status)
    name = " ".join(req.name.split())
    if not name:
        raise ValueError("project name must not be empty")
    repos = list(dict.fromkeys(validate_repo(normalize_repo(r)) for r in req.repos))
    now = db.now_iso()
    with db.transaction() as c:
        cur = c.execute(
            "INSERT INTO projects(name, slug, description, status, use_in_brief, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 1, ?, ?)",
            (name, _unique_slug(c, name), req.description.strip(), req.status, now, now),
        )
        project_id = int(cur.lastrowid)
        seen: set[str] = set()
        for full in repos:
            if full.lower() in seen:
                continue
            seen.add(full.lower())
            c.execute("INSERT INTO project_repos(project_id, full_name, added_at) VALUES (?, ?, ?)",
                      (project_id, full, now))
    return get_project(project_id)


def update_project(project_id: int, patch: ProjectPatch) -> Project:
    """Rename (new slug), edit description, change status or the brief toggle. Raises LookupError."""
    with db.transaction() as c:
        row = _require(c, project_id)
        updates: dict[str, Any] = {}
        if patch.name is not None:
            name = " ".join(patch.name.split())
            if not name:
                raise ValueError("project name must not be empty")
            if name != row["name"]:
                updates["name"] = name
                updates["slug"] = _unique_slug(c, name, exclude_id=project_id)
        if patch.description is not None and patch.description.strip() != row["description"]:
            updates["description"] = patch.description.strip()
        if patch.status is not None and patch.status != row["status"]:
            _check_status(patch.status)
            updates["status"] = patch.status
        if patch.use_in_brief is not None and int(patch.use_in_brief) != row["use_in_brief"]:
            updates["use_in_brief"] = int(patch.use_in_brief)
        if updates:
            updates["updated_at"] = db.now_iso()
            c.execute(f"UPDATE projects SET {', '.join(f'{k} = ?' for k in updates)} WHERE id = ?",
                      (*updates.values(), project_id))
    return get_project(project_id)


def delete_project(project_id: int) -> None:
    """Delete a project (papers stay in the library; a linked Zotero collection is left untouched)."""
    if db.conn().execute("DELETE FROM projects WHERE id = ?", (project_id,)).rowcount == 0:
        raise LookupError(f"project not found: {project_id}")


# ------------------------------------------------------------------------------------------------
# Repos
# ------------------------------------------------------------------------------------------------
def add_repo(project_id: int, repo: str) -> Project:
    """Link a GitHub repo (normalised, validated when connected). Linking twice is a no-op."""
    with db.transaction() as c:
        _require(c, project_id)
    full = validate_repo(normalize_repo(repo))
    with db.transaction() as c:
        _require(c, project_id)
        cur = c.execute(
            "INSERT OR IGNORE INTO project_repos(project_id, full_name, added_at) VALUES (?, ?, ?)",
            (project_id, full, db.now_iso()),
        )
        if cur.rowcount:
            _touch(c, project_id)
    return get_project(project_id)


def remove_repo(project_id: int, full_name: str) -> Project:
    """Unlink a repo. Raises LookupError when the project or link doesn't exist."""
    with db.transaction() as c:
        _require(c, project_id)
        cur = c.execute("DELETE FROM project_repos WHERE project_id = ? AND full_name = ?", (project_id, full_name))
        if cur.rowcount == 0:
            raise LookupError(f"repository {full_name} is not linked to this project")
        _touch(c, project_id)
    return get_project(project_id)


# ------------------------------------------------------------------------------------------------
# Papers
# ------------------------------------------------------------------------------------------------
def _resolve_ids(paper_ids: list[str]) -> list[str]:
    resolved: list[str] = []
    missing: list[str] = []
    for ref in paper_ids:
        pid = papers.resolve_paper_id(ref.strip()) if ref and ref.strip() else None
        if pid is None:
            missing.append(ref)
        elif pid not in resolved:
            resolved.append(pid)
    if missing:
        shown = ", ".join(missing[:5]) + (f" (and {len(missing) - 5} more)" if len(missing) > 5 else "")
        raise LookupError(f"paper not found: {shown}")
    return resolved


def attach_papers(project_id: int, paper_ids: list[str], role: str, *, origin: str = "ui") -> list[str]:
    """Add existing papers (canonical ids) with `role`; papers already in the project change to `role`.

    Inbox papers join the library as to_read (no alphaXiv push). Assigns cite keys, notifies Zotero
    (unless origin='zotero') and queues bibtex_fill for papers without an entry. Returns the ids whose
    membership changed.
    """
    if role not in ROLES:
        raise ValueError(f"invalid role {role!r}; expected one of {list(ROLES)}")
    now = db.now_iso()
    changed: list[str] = []
    with db.transaction() as c:
        _require(c, project_id)
        for pid in paper_ids:
            cur = c.execute("SELECT role FROM project_papers WHERE project_id = ? AND paper_id = ?",
                            (project_id, pid)).fetchone()
            if cur is None:
                c.execute("INSERT INTO project_papers(project_id, paper_id, role, note, added_at) VALUES (?, ?, ?, '', ?)",
                          (project_id, pid, role, now))
                changed.append(pid)
            elif cur["role"] != role:
                c.execute("UPDATE project_papers SET role = ? WHERE project_id = ? AND paper_id = ?",
                          (role, project_id, pid))
                changed.append(pid)
        if changed:
            _touch(c, project_id)
    for pid in paper_ids:
        row = papers.get_paper(pid)
        if row is not None and row["status"] == "inbox":
            papers.upsert_paper({"id": pid}, origin="project", status="to_read")
    needs_entry: list[str] = []
    for pid in changed:
        try:
            bibtex.ensure_cite_key(pid)
        except LookupError:
            continue
        row = papers.get_paper(pid)
        if row is not None and not row["bibtex"]:
            needs_entry.append(pid)
    if origin != "zotero":
        for pid in changed:
            _notify_zotero(project_id, pid, role)
    if needs_entry:
        bibtex.submit_fill(needs_entry)
    return changed


def add_papers(project_id: int, paper_ids: list[str], role: str = "cite", *, origin: str = "ui") -> Project:
    """Add papers by id (any arXiv id form works). Raises LookupError for an unknown project or paper."""
    with db.transaction() as c:
        _require(c, project_id)
    attach_papers(project_id, _resolve_ids(paper_ids), role, origin=origin)
    return get_project(project_id)


def _project_paper(project_id: int, paper_id: str) -> ProjectPaper:
    for pp in _papers(project_id):
        if pp.paper.id == paper_id:
            return pp
    raise LookupError(f"paper {paper_id} is not in this project")


def _member_id(c: sqlite3.Connection, project_id: int, paper_ref: str) -> str:
    _require(c, project_id)
    pid = papers.resolve_paper_id(paper_ref) or paper_ref
    if c.execute("SELECT 1 FROM project_papers WHERE project_id = ? AND paper_id = ?", (project_id, pid)).fetchone() is None:
        raise LookupError(f"paper {paper_ref} is not in this project")
    return pid


def update_project_paper(project_id: int, paper_ref: str, patch: ProjectPaperPatch, *, origin: str = "ui") -> ProjectPaper:
    """Change a paper's role and/or note in the project. Raises LookupError."""
    role_changed = False
    with db.transaction() as c:
        pid = _member_id(c, project_id, paper_ref)
        cur = c.execute("SELECT role, note FROM project_papers WHERE project_id = ? AND paper_id = ?",
                        (project_id, pid)).fetchone()
        updates: dict[str, Any] = {}
        if patch.role is not None and patch.role != cur["role"]:
            updates["role"] = patch.role
            role_changed = True
        if patch.note is not None and patch.note.strip() != cur["note"]:
            updates["note"] = patch.note.strip()
        if updates:
            c.execute(f"UPDATE project_papers SET {', '.join(f'{k} = ?' for k in updates)} "
                      "WHERE project_id = ? AND paper_id = ?", (*updates.values(), project_id, pid))
            _touch(c, project_id)
    if role_changed and origin != "zotero":
        _notify_zotero(project_id, pid, patch.role)
    return _project_paper(project_id, pid)


def remove_project_paper(project_id: int, paper_ref: str, *, origin: str = "ui") -> None:
    """Remove a paper from the project (it stays in the library). Raises LookupError."""
    with db.transaction() as c:
        pid = _member_id(c, project_id, paper_ref)
        c.execute("DELETE FROM project_papers WHERE project_id = ? AND paper_id = ?", (project_id, pid))
        _touch(c, project_id)
    if origin != "zotero":
        _notify_zotero(project_id, pid, None)


def import_into_project(project_id: int, req: ProjectImportRequest) -> ImportResult:
    """Import references (ids / URLs / titles / BibTeX) into the library and attach every resolved paper
    (new and existing) to the project with `req.role`. New papers get `req.status`."""
    with db.transaction() as c:
        _require(c, project_id)
    result = importer.import_references(
        ImportRequest(text=req.text, status=req.status, tags=[], push_to_alphaxiv=req.push_to_alphaxiv)
    )
    ids = [p.id for p in result.added] + [p.id for p in result.existing]
    if ids:
        attach_papers(project_id, list(dict.fromkeys(ids)), req.role)
    return result


# ------------------------------------------------------------------------------------------------
# Export & suggestions
# ------------------------------------------------------------------------------------------------
def export_bibtex(project_id: int, role: str | None = None) -> tuple[str, str]:
    """(filename, .bib text) for the project's papers (optionally one role), sorted by cite key."""
    if role is not None and role not in ROLES:
        raise ValueError(f"invalid role {role!r}; expected one of {list(ROLES)}")
    c = db.conn()
    row = _require(c, project_id)
    sql = "SELECT paper_id FROM project_papers WHERE project_id = ?"
    params: list[Any] = [project_id]
    if role:
        sql += " AND role = ?"
        params.append(role)
    ids = [r["paper_id"] for r in c.execute(sql, params)]
    scope = f" ({role} only)" if role else ""
    header = f"Exported by Research Assist {db.today_local().isoformat()} — project {row['name']}{scope}"
    return f"{row['slug']}.bib", bibtex.export_bib(ids, header)


def profile(project_id: int) -> list[tuple[str, float]]:
    """(text, weight) entries describing the project: name + description, repo summaries, paper titles."""
    proj = get_project(project_id)
    entries: list[tuple[str, float]] = []
    head = f"{proj.name}. {proj.description}".strip()
    entries.append((head, 1.0 if proj.description.strip() else 0.5))
    for r in proj.repos:
        text = r.summary or r.description
        if text:
            entries.append((f"{r.full_name.split('/')[-1]}: {text}", 0.7))
    recent = sorted(proj.papers, key=lambda pp: pp.added_at, reverse=True)[:PROFILE_TITLES]
    for pp in recent:
        entries.append((pp.paper.title, 0.8 if pp.role == "cite" else 0.6))
    return entries


def suggestions(project_id: int, limit: int = 10) -> list[SearchHit]:
    """Library papers (any status but archived) most similar to the project and not already in it."""
    prof = profile(project_id)
    members = {r["paper_id"] for r in db.conn().execute(
        "SELECT paper_id FROM project_papers WHERE project_id = ?", (project_id,))}
    ranked = search.rank_by_profile(prof, statuses=SUGGESTION_STATUSES, limit=max(1, min(limit, 50)),
                                    exclude=members)
    summaries = papers.get_summaries([pid for pid, _ in ranked])
    return [SearchHit(**summaries[pid].model_dump(), score=round(score, 4))
            for pid, score in ranked if pid in summaries]


def brief_projects(max_titles: int = 20) -> list[dict[str, Any]]:
    """Active projects with use_in_brief: name, description, repo summaries, latest paper titles."""
    c = db.conn()
    out = []
    for p in c.execute(
        "SELECT id, name, description FROM projects WHERE status = 'active' AND use_in_brief = 1 "
        "ORDER BY updated_at DESC, id DESC"
    ).fetchall():
        repos = []
        for r in _repos(p["id"]):
            repos.append({"name": r.full_name, "summary": r.summary or r.description or ""})
        titles = [r["title"] for r in c.execute(
            "SELECT pa.title FROM project_papers pp JOIN papers pa ON pa.id = pp.paper_id "
            "WHERE pp.project_id = ? ORDER BY pp.added_at DESC, pp.rowid DESC LIMIT ?",
            (p["id"], max_titles),
        )]
        out.append({"id": p["id"], "name": p["name"], "description": p["description"] or "",
                    "repos": repos, "paper_titles": titles})
    return out
