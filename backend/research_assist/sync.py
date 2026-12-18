"""Two-way alphaXiv library sync (docs/ARCHITECTURE.md "Status model and two-way sync").

Jobs:
  * 'alphaxiv_sync' (pull) — one list_library bridge call → mirror folders and memberships, upsert
    papers, apply remote status changes (3-way merge against papers.remote_status), flag papers that
    vanished from alphaXiv. Chains 'enrich' when new papers appeared and 'interests_seed' when there are
    no interests yet.
  * 'alphaxiv_outbox' (push) — make alphaXiv's default-folder membership match local status changes
    queued by papers.enqueue_alphaxiv; loops until no pending operations remain. Per batch: one session
    saves and asks alphaXiv which folders hold the papers (list_library with paper_ids_or_urls; the local
    mirror can be hours old), a second removes them from the folders they must leave, only for papers
    whose saves succeeded.

The two jobs share one lock so a push never lands between a pull's listing and its merge (that would
make the pull see a stale remote state as a remote change). jobs.py keeps a job run by hand from the
command line from overlapping the server's jobs (this lock only works within one process).
"""

from __future__ import annotations

import json
import logging
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from . import alphaxiv, arxiv, db, demo, jobs, papers
from .claude_cli import ToolCall

log = logging.getLogger(__name__)

TO_READ, READING, COMPLETED = "default-to-read", "default-reading", "default-completed"
DEFAULT_TYPES = (TO_READ, READING, COMPLETED)

# Desired default-folder membership per local status: True = must contain the paper, False = must not.
# Folders not listed (custom folders, and Completed for 'archived') are left untouched. Each entry makes
# derive_status(membership) agree with the status, so a push is never read back as a remote change.
STATUS_MEMBERSHIP: dict[str, dict[str, bool]] = {
    "to_read": {TO_READ: True, READING: False, COMPLETED: False},
    "reading": {TO_READ: False, READING: True, COMPLETED: False},
    "done": {TO_READ: False, READING: False, COMPLETED: True},
    "archived": {TO_READ: False, READING: False},
    "inbox": {},
}

BATCH_OPS = 50        # outbox operations per agent run
MAX_IDS_PER_CALL = 50 # alphaXiv save/remove accept at most 50 papers per call
MAX_ATTEMPTS = 5
OUTBOX_TIMEOUT_S = 300

_lock = threading.RLock()  # re-entrant: jobs run inline (tests, CLI) may nest


def derive_status(folder_types: set[str]) -> str:
    """Local status implied by a paper's alphaXiv folder types (Completed > Reading > any folder)."""
    if COMPLETED in folder_types:
        return "done"
    if READING in folder_types:
        return "reading"
    return "to_read"


def _remote_status(folder_types: set[str]) -> str | None:
    """remote_status for a membership: None when the paper is in no folder (not in alphaXiv)."""
    return derive_status(folder_types) if folder_types else None


# ------------------------------------------------------------------------------------------------
# Pull
# ------------------------------------------------------------------------------------------------
@dataclass
class _Remote:
    paper_id: str
    fields: dict[str, Any]
    folders: set[str] = field(default_factory=set)


def _paper_identity(p: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """(canonical id, upsert fields) for a list_library paper entry, or None if malformed."""
    upid = p.get("universal_paper_id")
    if not isinstance(upid, str) or not upid.strip():
        return None
    upid = upid.strip().removeprefix("ax:")
    aid = arxiv.normalize_arxiv_id(upid) if p.get("type", "public") != "private" else None
    pid = aid or f"ax:{upid}"
    title = " ".join(str(p.get("title") or "").split())
    pub = p.get("publication_date")
    fields: dict[str, Any] = {
        "id": pid,
        "arxiv_id": aid,
        "alphaxiv_id": upid,
        "title": title or None,
        "published_date": pub[:10] if isinstance(pub, str) and len(pub) >= 10 else None,
        "source": "alphaxiv",
        "in_alphaxiv": True,
    }
    return pid, fields


def _parse_listing(data: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, _Remote], set[str]]:
    """Folders, remote papers keyed by canonical id, and ids of folders whose paper list is incomplete."""
    folders: list[dict[str, Any]] = []
    remote: dict[str, _Remote] = {}
    incomplete: set[str] = set()
    for f in data.get("folders") or []:
        if not isinstance(f, dict) or not f.get("folder_id") or not f.get("type"):
            continue
        fid = str(f["folder_id"])
        folders.append(f)
        plist = f.get("papers")
        if not isinstance(plist, list) or f.get("papers_truncated"):
            incomplete.add(fid)
        for p in plist if isinstance(plist, list) else []:
            ident = _paper_identity(p) if isinstance(p, dict) else None
            if ident is None:
                continue
            pid, fields = ident
            entry = remote.setdefault(pid, _Remote(pid, fields))
            entry.folders.add(fid)
    return folders, remote, incomplete


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _has_pending_op(paper_id: str) -> bool:
    return db.conn().execute(
        "SELECT 1 FROM alphaxiv_outbox WHERE paper_id = ? AND status = 'pending' LIMIT 1", (paper_id,)
    ).fetchone() is not None


def run_sync(ctx: jobs.JobContext) -> dict[str, Any]:
    """Pull the alphaXiv library into the local database. Caller must hold `_lock`."""
    ctx.progress("listing the alphaXiv library (via the agent harness)")
    data = alphaxiv.list_library()
    folders, remote, incomplete = _parse_listing(data)
    types = {str(f["type"]) for f in folders}
    if not set(DEFAULT_TYPES) <= types:
        raise alphaxiv.AlphaxivError(
            "list_library returned no default folders (Want to read / Reading / Completed); refusing to sync"
        )
    ctx.progress(f"mirroring {len(folders)} folders and {len(remote)} papers")
    now = db.now_iso()
    folder_type = {str(f["folder_id"]): str(f["type"]) for f in folders}
    with db.transaction() as c:
        # No folders mirrored yet: this is the first alphaXiv sync (see the reading dates below).
        first_sync = c.execute("SELECT 1 FROM folders LIMIT 1").fetchone() is None
        for f in folders:
            c.execute(
                "INSERT INTO folders(folder_id, name, type, parent_id, sharing_status, paper_count, synced_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(folder_id) DO UPDATE SET name = excluded.name, "
                "type = excluded.type, parent_id = excluded.parent_id, sharing_status = excluded.sharing_status, "
                "paper_count = excluded.paper_count, synced_at = excluded.synced_at",
                (str(f["folder_id"]), str(f.get("name") or ""), str(f["type"]), f.get("parent_id"),
                 f.get("sharing_status"), _int(f.get("paper_count")), now),
            )
        gone = [r["folder_id"] for r in c.execute("SELECT folder_id FROM folders")
                if r["folder_id"] not in folder_type]
        for fid in gone:
            c.execute("DELETE FROM folders WHERE folder_id = ?", (fid,))
    if gone:
        ctx.log(f"removed {len(gone)} folders that no longer exist on alphaXiv")

    # Papers: upsert metadata; brand-new papers get the derived status directly.
    new_ids: list[str] = []
    errors = 0
    ids: dict[str, str] = {}   # remote canonical id -> local row id
    for pid, r in remote.items():
        derived = derive_status({folder_type[f] for f in r.folders})
        try:
            if papers.get_paper(pid) is None:
                local_id, created = papers.upsert_paper(
                    {**r.fields, "remote_status": derived}, origin="alphaxiv_sync", status=derived
                )
            else:
                local_id, created = papers.upsert_paper(r.fields, origin="alphaxiv_sync")
        except Exception as e:  # noqa: BLE001 - one bad entry must not stop the sync
            errors += 1
            ctx.log(f"could not store paper {pid}: {e}")
            continue
        ids[pid] = local_id
        if created:
            new_ids.append(local_id)

    # A sample-library paper the user's alphaXiv library also holds is theirs now (pushed like any other).
    released = demo.release(ids.values())
    if released:
        ctx.log(f"{len(released)} sample papers are in your alphaXiv library; they stay when the sample is removed")

    # Memberships: complete folders are replaced; incomplete ones only gain the listed papers.
    with db.transaction() as c:
        for fid in folder_type:
            members = {ids[pid] for pid, r in remote.items() if fid in r.folders and pid in ids}
            if fid not in incomplete:
                c.execute("DELETE FROM paper_folders WHERE folder_id = ?", (fid,))
            c.executemany(
                "INSERT OR IGNORE INTO paper_folders(paper_id, folder_id) VALUES (?, ?)",
                [(m, fid) for m in sorted(members)],
            )

    # 3-way merge of statuses (pending ops are checked per paper, just before applying).
    created_set = set(new_ids)
    status_changes = 0
    c = db.conn()
    for local_id in ids.values():
        if local_id in created_set:
            continue
        ftypes = {r["type"] for r in c.execute(
            "SELECT f.type FROM paper_folders pf JOIN folders f ON f.folder_id = pf.folder_id WHERE pf.paper_id = ?",
            (local_id,),
        )}
        derived = derive_status(ftypes)
        row = c.execute("SELECT status, remote_status FROM papers WHERE id = ?", (local_id,)).fetchone()
        if row is None or row["remote_status"] == derived:
            continue
        if _has_pending_op(local_id):
            ctx.log(f"{local_id}: alphaXiv says {derived}, but a local change is waiting to be pushed; keeping local")
        elif row["status"] != derived:
            # On the first sync the folder says where the paper already sat, not that it was
            # started/finished now: reading dates stay as they are. Later pulls see real moves and stamp them.
            papers.set_status(local_id, derived, origin="alphaxiv_sync", reading_dates=not first_sync)
            status_changes += 1
        c.execute("UPDATE papers SET remote_status = ?, in_alphaxiv = 1 WHERE id = ?", (derived, local_id))

    # Papers that left alphaXiv (only when the listing is complete).
    vanished = 0
    if incomplete:
        names = sorted(str(f.get("name")) for f in folders if str(f["folder_id"]) in incomplete)
        msg = f"alphaXiv listing is incomplete for {', '.join(names)}; not marking any paper as removed"
        log.warning(msg)
        ctx.log("warning: " + msg)
    else:
        present = set(ids.values()) | set(remote)   # entries that failed to store are not "vanished"
        stale = [r["id"] for r in c.execute("SELECT id FROM papers WHERE in_alphaxiv = 1") if r["id"] not in present]
        with db.transaction() as tc:
            tc.executemany(
                "UPDATE papers SET in_alphaxiv = 0, remote_status = NULL, updated_at = ? WHERE id = ?",
                [(now, pid) for pid in stale],
            )
        vanished = len(stale)

    stale_qa = alphaxiv.fail_stale_questions()
    if stale_qa:
        ctx.log(f"marked {stale_qa} interrupted questions as failed")
    if new_ids:
        ctx.chain("enrich")
        if "fulltext" in jobs.registered_kinds():          # index the new papers' PDFs (docs/SOURCES.md)
            ctx.chain("fulltext")
    if "interests_seed" in jobs.registered_kinds() and not c.execute("SELECT 1 FROM interests LIMIT 1").fetchone():
        ctx.chain("interests_seed")
    if "alphaxiv_notes_sync" in jobs.registered_kinds():   # highlights/notes (docs/SOURCES.md)
        ctx.chain("alphaxiv_notes_sync")
    result = {
        "folders": len(folders),
        "papers": len(ids),
        "new": len(new_ids),
        "status_changes": status_changes,
        "vanished": vanished,
    }
    if errors:
        result["errors"] = errors
    ctx.progress(
        f"synced {len(folders)} folders, {len(ids)} papers: {len(new_ids)} new, {status_changes} status "
        f"changes from alphaXiv, {vanished} no longer in alphaXiv" + (f", {errors} errors" if errors else "")
    )
    return result


@jobs.job("alphaxiv_sync", "Mirror the alphaXiv library (folders, papers, reading status) locally")
def alphaxiv_sync_job(ctx: jobs.JobContext) -> dict[str, Any]:
    with _lock:
        return run_sync(ctx)


# ------------------------------------------------------------------------------------------------
# Push
# ------------------------------------------------------------------------------------------------
@dataclass
class _Call:
    tool: str                       # save_papers_to_folder | remove_papers_from_folder
    folder_id: str
    items: list[tuple[str, str]]    # (paper_id, alphaXiv ref)

    @property
    def args(self) -> dict[str, Any]:
        return {"paper_ids_or_urls": [ref for _, ref in self.items], "folder_id": self.folder_id}


@dataclass
class _Plan:
    saves: list[_Call]              # first round (saving is idempotent, so always made)
    # second round: per paper, the folders it must leave (removed only where alphaXiv has it)
    unwanted: dict[str, list[str]]
    refs: dict[str, str]            # paper id -> alphaXiv ref
    # ops resolved without a call: op id -> (final status, note)
    resolved: dict[int, tuple[str, str]]
    # op ids per paper that need the paper's calls to succeed
    ops_by_paper: dict[str, list[int]]


def _paper_ref(row: dict[str, Any]) -> str | None:
    """How alphaXiv tools address a paper: arXiv id, else the private upload's uuid."""
    if row.get("arxiv_id"):
        return str(row["arxiv_id"])
    ax = (row.get("alphaxiv_id") or "").removeprefix("ax:").strip()
    return ax or None


def _ref_key(ref: str) -> str:
    """Comparable form of an alphaXiv paper reference (arXiv id without version, or lowercased uuid)."""
    ref = ref.strip().removeprefix("ax:")
    return arxiv.normalize_arxiv_id(ref) or ref.lower()


def _default_folder_ids() -> dict[str, str]:
    rows = db.conn().execute(
        f"SELECT type, folder_id FROM folders WHERE type IN ({','.join('?' * len(DEFAULT_TYPES))})", DEFAULT_TYPES
    ).fetchall()
    return {r["type"]: r["folder_id"] for r in rows}


def _membership(paper_id: str) -> dict[str, str]:
    """folder_id -> folder type for the paper's known alphaXiv folders."""
    return {r["folder_id"]: r["type"] for r in db.conn().execute(
        "SELECT pf.folder_id, f.type FROM paper_folders pf JOIN folders f ON f.folder_id = pf.folder_id "
        "WHERE pf.paper_id = ?", (paper_id,),
    )}


def _chunked(tool: str, groups: dict[str, list[tuple[str, str]]]) -> list[_Call]:
    calls: list[_Call] = []
    for fid, items in groups.items():
        for i in range(0, len(items), MAX_IDS_PER_CALL):
            calls.append(_Call(tool, fid, items[i:i + MAX_IDS_PER_CALL]))
    return calls


def plan_outbox(ops: list[dict[str, Any]], default_folders: dict[str, str]) -> _Plan:
    """Turn pending outbox ops into save calls (≤50 papers per call) and per-paper folders to leave.

    Removals are planned later (plan_removals) from alphaXiv's current membership: the local mirror may
    be hours old, and a removal it doesn't know about would leave alphaXiv implying another status.
    """
    resolved: dict[int, tuple[str, str]] = {}
    wanted: dict[str, dict[str, bool]] = {}          # paper -> folder -> must contain
    op_ids: dict[str, list[int]] = defaultdict(list)
    refs: dict[str, str] = {}
    for op in sorted(ops, key=lambda o: o["id"]):
        row = papers.get_paper(op["paper_id"])
        if row is None:
            resolved[op["id"]] = ("done", "paper no longer exists locally")
            continue
        ref = _paper_ref(row)
        if ref is None:
            resolved[op["id"]] = ("done", "skipped: paper has no arXiv or alphaXiv id")
            continue
        args = db.loads(op["args"], {}) if isinstance(op["args"], str) else (op["args"] or {})
        changes: dict[str, bool] = {}
        if op["op"] == "set_status":
            status = args.get("status")
            if status not in STATUS_MEMBERSHIP:
                resolved[op["id"]] = ("failed", f"invalid status {status!r}")
                continue
            changes = {default_folders[t]: want for t, want in STATUS_MEMBERSHIP[status].items()}
        elif op["op"] in ("add_to_folder", "remove_from_folder"):
            fid = args.get("folder_id")
            if not isinstance(fid, str) or not fid:
                resolved[op["id"]] = ("failed", "missing folder_id")
                continue
            changes = {fid: op["op"] == "add_to_folder"}
        else:
            resolved[op["id"]] = ("failed", f"unknown operation {op['op']!r}")
            continue
        refs[row["id"]] = ref
        wanted.setdefault(row["id"], {}).update(changes)
        op_ids[row["id"]].append(op["id"])

    saves: dict[str, list[tuple[str, str]]] = defaultdict(list)
    unwanted: dict[str, list[str]] = {}
    for pid, changes in wanted.items():
        for fid, want in changes.items():
            if want:
                saves[fid].append((pid, refs[pid]))
            else:
                unwanted.setdefault(pid, []).append(fid)
    return _Plan(saves=_chunked("save_papers_to_folder", saves), unwanted=unwanted, refs=refs,
                 resolved=resolved, ops_by_paper=dict(op_ids))


def _membership_checks(plan: _Plan) -> list[tuple[str, dict[str, Any]]]:
    """list_library calls asking alphaXiv which folders hold the papers that must leave some."""
    refs = [plan.refs[pid] for pid in plan.unwanted]
    return [("list_library", {"paper_ids_or_urls": refs[i:i + MAX_IDS_PER_CALL]})
            for i in range(0, len(refs), MAX_IDS_PER_CALL)]


def _parse_membership(results: list[ToolCall], refs: dict[str, str]) -> dict[str, set[str]]:
    """paper id -> folder ids alphaXiv reports it in, from list_library(paper_ids_or_urls) results.

    Result shape: {folders: [...], paper_membership: [{universal_paper_id, in_folders: [{folder_id, ...}]}]}.
    Papers missing from the answer (or whose call failed) are left out.
    """
    pid_by_ref = {_ref_key(ref): pid for pid, ref in refs.items()}
    out: dict[str, set[str]] = {}
    for res in results:
        if res.is_error:
            continue
        try:
            data = json.loads(res.result_text or "")
        except ValueError:
            continue
        entries = data.get("paper_membership") if isinstance(data, dict) else None
        for e in entries if isinstance(entries, list) else []:
            if not isinstance(e, dict) or not isinstance(e.get("in_folders"), list):
                continue
            pid = pid_by_ref.get(_ref_key(str(e.get("universal_paper_id") or "")))
            if pid is not None:
                out[pid] = {str(f["folder_id"]) for f in e["in_folders"] if isinstance(f, dict) and f.get("folder_id")}
    return out


def plan_removals(plan: _Plan, remote: dict[str, set[str]], skip: set[str]) -> list[_Call]:
    """Second-round calls: take each paper out of the unwanted folders alphaXiv has it in.

    `remote` is alphaXiv's current membership (the local mirror stands in for papers it didn't report).
    Papers in `skip` (a save of theirs failed) keep their folders, so a status move never ends with the
    paper in no folder; their ops are retried and remove next time.
    """
    removes: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for pid, fids in plan.unwanted.items():
        if pid in skip:
            continue
        current = remote[pid] if pid in remote else set(_membership(pid))
        for fid in fids:
            if fid in current:
                removes[fid].append((pid, plan.refs[pid]))
    return _chunked("remove_papers_from_folder", removes)


def _finish_ops(c: Any, op_ids: list[int], status: str, error: str | None, now: str) -> None:
    for oid in op_ids:
        c.execute(
            "UPDATE alphaxiv_outbox SET status = ?, last_error = ?, attempts = attempts + 1, updated_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (status, error, now, oid),
        )


def _fail_or_retry(c: Any, op_ids: list[int], error: str, now: str) -> int:
    """Count an attempt; ops that reached MAX_ATTEMPTS become 'failed'. Returns how many failed."""
    failed = 0
    for oid in op_ids:
        row = c.execute("SELECT attempts FROM alphaxiv_outbox WHERE id = ? AND status = 'pending'", (oid,)).fetchone()
        if row is None:
            continue
        final = row["attempts"] + 1 >= MAX_ATTEMPTS
        failed += final
        c.execute(
            "UPDATE alphaxiv_outbox SET status = ?, attempts = attempts + 1, last_error = ?, updated_at = ? "
            "WHERE id = ?",
            ("failed" if final else "pending", error[:1000], now, oid),
        )
    return failed


def _mirror_add(c: Any, paper_id: str, folder_id: str) -> None:
    """Record a membership, unless the paper was deleted (or the folder is unknown) meanwhile."""
    c.execute(
        "INSERT OR IGNORE INTO paper_folders(paper_id, folder_id) SELECT ?, ? "
        "WHERE EXISTS (SELECT 1 FROM papers WHERE id = ?) AND EXISTS (SELECT 1 FROM folders WHERE folder_id = ?)",
        (paper_id, folder_id, paper_id, folder_id),
    )


def _apply_results(
    plan: _Plan, outcomes: list[tuple[_Call, ToolCall]], remote: dict[str, set[str]] | None = None,
) -> dict[str, int]:
    """Record call outcomes: paper_folders, remote_status/in_alphaxiv and op statuses.

    `remote` (alphaXiv's membership of the checked papers, fetched alongside the saves) replaces their
    mirror rows first; the saves and removals are then applied on top.
    """
    now = db.now_iso()
    errors: dict[str, str] = {}
    counts = {"done": 0, "failed": 0, "retrying": 0}
    with db.transaction() as c:
        for pid, fids in (remote or {}).items():
            c.execute("DELETE FROM paper_folders WHERE paper_id = ?", (pid,))
            for fid in sorted(fids):
                _mirror_add(c, pid, fid)
        for call, res in outcomes:
            if res.is_error:
                msg = f"{call.tool}: {(res.result_text or 'error').strip()[:500]}"
                for pid, _ in call.items:
                    errors.setdefault(pid, msg)
                continue
            for pid, _ in call.items:
                if call.tool == "save_papers_to_folder":
                    _mirror_add(c, pid, call.folder_id)
                else:
                    c.execute("DELETE FROM paper_folders WHERE paper_id = ? AND folder_id = ?", (pid, call.folder_id))
        for oid, (status, note) in plan.resolved.items():
            _finish_ops(c, [oid], status, note, now)
            counts["failed" if status == "failed" else "done"] += 1
        for pid, op_ids in plan.ops_by_paper.items():
            if pid in errors:
                n_failed = _fail_or_retry(c, op_ids, errors[pid], now)
                counts["failed"] += n_failed
                counts["retrying"] += len(op_ids) - n_failed
                continue
            types = {r["type"] for r in c.execute(
                "SELECT f.type FROM paper_folders pf JOIN folders f ON f.folder_id = pf.folder_id "
                "WHERE pf.paper_id = ?", (pid,),
            )}
            c.execute(
                "UPDATE papers SET remote_status = ?, in_alphaxiv = ?, updated_at = ? WHERE id = ?",
                (_remote_status(types), 1 if types else 0, now, pid),
            )
            _finish_ops(c, op_ids, "done", None, now)
            counts["done"] += len(op_ids)
    return counts


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' * (n != 1)}"


def _process_batch(ctx: jobs.JobContext, ops: list[dict[str, Any]]) -> dict[str, int]:
    """Push one batch in up to two agent runs.

    1. the saves, plus list_library(paper_ids_or_urls) for the papers that must leave folders;
    2. the removals, from that fresh membership, for papers whose saves all succeeded.
    """
    defaults = _default_folder_ids()
    if len(defaults) < len(DEFAULT_TYPES):
        ctx.progress("alphaXiv default folders unknown; syncing the library first")
        run_sync(ctx)
        defaults = _default_folder_ids()
        if len(defaults) < len(DEFAULT_TYPES):
            raise alphaxiv.AlphaxivError("alphaXiv default folders (Want to read / Reading / Completed) not found")
    plan = plan_outbox(ops, defaults)
    checks = _membership_checks(plan)
    outcomes: list[tuple[_Call, ToolCall]] = []
    remote: dict[str, set[str]] = {}
    sessions = 0
    first = [(call.tool, call.args) for call in plan.saves] + checks
    if first:
        n_papers = len(plan.ops_by_paper)
        ctx.progress(f"pushing {_plural(n_papers, 'paper change')} to alphaXiv "
                     f"({_plural(len(plan.saves), 'save call')}, checking the folders of "
                     f"{_plural(len(plan.unwanted), 'paper')})")
        results = alphaxiv.call_tools(first, timeout_s=OUTBOX_TIMEOUT_S, strict=False)
        sessions += 1
        outcomes += list(zip(plan.saves, results[:len(plan.saves)], strict=True))
        remote = _parse_membership(results[len(plan.saves):], plan.refs)
    failed_saves = {pid for call, res in outcomes if res.is_error for pid, _ in call.items}
    unknown = sorted(pid for pid in plan.unwanted if pid not in remote and pid not in failed_saves)
    if unknown:
        ctx.log(f"alphaXiv did not report the folders of {', '.join(unknown[:10])}"
                f"{' …' if len(unknown) > 10 else ''}; using the last synced membership for them")
    removals = plan_removals(plan, remote, failed_saves)
    if removals:
        ctx.progress(f"removing papers from alphaXiv folders ({_plural(len(removals), 'call')})")
        try:
            results = alphaxiv.call_tools(
                [(call.tool, call.args) for call in removals], timeout_s=OUTBOX_TIMEOUT_S, strict=False
            )
        except alphaxiv.AlphaxivError as e:
            # The saves went through and are recorded below; the removals are retried with their ops.
            results = [ToolCall(id="", name=call.tool, input=call.args, result_text=str(e), is_error=True)
                       for call in removals]
        sessions += 1
        outcomes += list(zip(removals, results, strict=True))
    counts = _apply_results(plan, outcomes, remote)
    counts["calls"] = len(plan.saves) + len(removals)
    counts["sessions"] = sessions
    return counts


@jobs.job("alphaxiv_outbox", "Push local status changes to alphaXiv folders (two-way sync)")
def alphaxiv_outbox_job(ctx: jobs.JobContext) -> dict[str, Any]:
    with _lock:
        c = db.conn()
        if not db.get_settings().alphaxiv_two_way_sync:
            n = c.execute(
                "UPDATE alphaxiv_outbox SET status = 'superseded', last_error = 'cancelled: two-way sync is off', "
                "updated_at = ? WHERE status = 'pending'", (db.now_iso(),),
            ).rowcount
            ctx.progress(f"two-way sync is off; cancelled {n} pending alphaXiv change{'s' * (n != 1)}")
            return {"processed": 0, "cancelled": n}
        totals = {"processed": 0, "done": 0, "failed": 0, "retrying": 0, "calls": 0, "sessions": 0}
        attempted: set[int] = set()
        while True:
            rows = c.execute("SELECT * FROM alphaxiv_outbox WHERE status = 'pending' ORDER BY id").fetchall()
            batch = [dict(r) for r in rows if r["id"] not in attempted][:BATCH_OPS]
            if not batch:
                break
            attempted.update(o["id"] for o in batch)
            try:
                counts = _process_batch(ctx, batch)
            except Exception as e:
                # The batch failed as a whole (harness/connector unavailable, or an unexpected error): count
                # an attempt for each op so a persistent problem ends in 'failed' rather than retrying forever.
                msg = str(e) if isinstance(e, alphaxiv.AlphaxivError) else f"{type(e).__name__}: {e}"
                if isinstance(e, alphaxiv.AlphaxivBusy):
                    # Every agent slot was taken (e.g. by the brief): nothing was tried, so no attempt is
                    # counted; the ops stay pending for the next outbox run.
                    with db.transaction() as tc:
                        tc.executemany(
                            "UPDATE alphaxiv_outbox SET last_error = ?, updated_at = ? "
                            "WHERE id = ? AND status = 'pending'",
                            [(msg[:1000], db.now_iso(), o["id"]) for o in batch],
                        )
                    ctx.log(f"push postponed for {len(batch)} operations: {msg}")
                    raise
                with db.transaction() as tc:
                    failed = _fail_or_retry(tc, [o["id"] for o in batch], msg, db.now_iso())
                ctx.log(f"push failed for {len(batch)} operations ({failed} gave up after {MAX_ATTEMPTS} attempts)")
                raise
            totals["processed"] += len(batch)
            for k in ("done", "failed", "retrying", "calls", "sessions"):
                totals[k] += counts[k]
        if totals["processed"] == 0:
            ctx.progress("no pending alphaXiv changes")
        else:
            ctx.progress(
                f"pushed {totals['done']} change{'s' * (totals['done'] != 1)} to alphaXiv in {totals['calls']} "
                f"call{'s' * (totals['calls'] != 1)}"
                + (f"; {totals['retrying']} will be retried" if totals["retrying"] else "")
                + (f"; {totals['failed']} failed" if totals["failed"] else "")
            )
        return totals

