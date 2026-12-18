"""sync.py: derive_status, the pull job (alphaxiv_sync) and the push job (alphaxiv_outbox)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from synthetic_library import (  # the made-up library in fixtures/list_library.json
    CUSTOM_ONLY,
    DATASETS_NAME,
    DATASETS_ONLY,
    DONE,
    FOUNDATION_MODELS,
    HOSTED,
    MEMBERSHIP_PAPER,
    N_DATASETS,
    N_FOLDERS,
    N_PAPERS,
    PRIVATE,
    PRIVATE_DATE,
    PRIVATE_FOLDER,
    PRIVATE_TITLE,
    READING,
    RL,
    RL_NAME,
    WTR,
    WTR_AND_RL,
    WTR_ONLY,
    WTR_ONLY_B,
    WTR_VANISHES,
)
from test_alphaxiv_support import Bridge

from research_assist import alphaxiv, arxiv, db, jobs, papers, sync
from research_assist.claude_cli import ALPHAXIV_PREFIX, ClaudeRun, ToolCall


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """No network, no chained jobs, no automatic outbox runs (tests submit the outbox explicitly)."""
    chained: list[str] = []
    monkeypatch.setattr(jobs.JobContext, "chain", lambda self, kind, args=None: chained.append(kind))
    monkeypatch.setattr(papers, "submit_outbox", lambda: None)
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda ids: {})
    return chained


def _folder_by_id(bridge: Bridge, folder_id: str) -> dict[str, Any]:
    return next(f for f in bridge.library["folders"] if f["folder_id"] == folder_id)


def _entry(bridge: Bridge, ref: str) -> dict[str, Any]:
    for f in bridge.library["folders"]:
        for p in f.get("papers") or []:
            if p["universal_paper_id"] == ref:
                return dict(p)
    return {"universal_paper_id": ref, "title": "A paper", "type": "public", "publication_date": "2026-01-02"}


def _save(bridge: Bridge, args: dict[str, Any]) -> str:
    f = _folder_by_id(bridge, args["folder_id"])
    for ref in args["paper_ids_or_urls"]:
        if not any(p["universal_paper_id"] == ref for p in f["papers"]):
            f["papers"].append(_entry(bridge, ref))
    f["paper_count"] = len(f["papers"])
    return "Saved."


def _remove(bridge: Bridge, args: dict[str, Any]) -> str:
    f = _folder_by_id(bridge, args["folder_id"])
    f["papers"] = [p for p in f["papers"] if p["universal_paper_id"] not in args["paper_ids_or_urls"]]
    f["paper_count"] = len(f["papers"])
    return "Removed."


def _list_library(bridge: Bridge, args: dict[str, Any]) -> str:
    """Like the real tool: the full listing, or with paper_ids_or_urls each paper's folders
    (shape recorded in fixtures/list_library_membership.json)."""
    if "paper_ids_or_urls" not in args:
        return json.dumps(bridge.library)
    folders = [{k: v for k, v in f.items() if k not in ("papers", "papers_truncated")} for f in bridge.library["folders"]]
    membership = [
        {"universal_paper_id": ref, "in_folders": [
            {"folder_id": f["folder_id"], "name": f["name"], "type": f["type"]} for f in bridge.library["folders"]
            if any(p["universal_paper_id"] == ref for p in f.get("papers") or [])
        ]}
        for ref in args["paper_ids_or_urls"]
    ]
    return json.dumps({"folders": folders, "paper_membership": membership})


@pytest.fixture
def bridge(fake_claude):
    """A stateful fake alphaXiv: saves and removals change bridge.library, which later calls see."""
    b = Bridge(fake_claude)
    b.on("save_papers_to_folder", lambda a: _save(b, a))
    b.on("remove_papers_from_folder", lambda a: _remove(b, a))
    b.on("list_library", lambda a: _list_library(b, a))
    return b


def check(*refs: str) -> tuple[str, dict]:
    """The membership check the push makes alongside its saves."""
    return (ALPHAXIV_PREFIX + "list_library", {"paper_ids_or_urls": list(refs)})


def save(folder: str, *refs: str) -> tuple[str, dict]:
    return (ALPHAXIV_PREFIX + "save_papers_to_folder", {"paper_ids_or_urls": list(refs), "folder_id": folder})


def remove(folder: str, *refs: str) -> tuple[str, dict]:
    return (ALPHAXIV_PREFIX + "remove_papers_from_folder", {"paper_ids_or_urls": list(refs), "folder_id": folder})


def run_job(kind: str) -> dict:
    job = jobs.get_job(jobs.submit(kind, trigger="manual"))
    assert job is not None
    return job


def sync_ok() -> dict:
    job = run_job("alphaxiv_sync")
    assert job["status"] == "succeeded", job["error"]
    return job["result"]


def row(pid: str) -> dict:
    return papers.get_paper(pid)


def folders_of(pid: str) -> set[str]:
    return {r["folder_id"] for r in db.conn().execute("SELECT folder_id FROM paper_folders WHERE paper_id = ?", (pid,))}


def outbox() -> list[dict]:
    return [dict(r) for r in db.conn().execute("SELECT * FROM alphaxiv_outbox ORDER BY id")]


def writes(bridge: Bridge) -> list[tuple[str, dict]]:
    return bridge.calls_of("save_papers_to_folder", "remove_papers_from_folder", "move_papers_between_folders")


# ------------------------------------------------------------------------------------------------
# derive_status
# ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("types,expected", [
    ({"default-completed", "default-reading", "default-to-read"}, "done"),
    ({"default-reading", "default-to-read", "custom"}, "reading"),
    ({"default-to-read"}, "to_read"),
    ({"custom"}, "to_read"),
    ({"private-papers"}, "to_read"),
])
def test_derive_status(types, expected):
    assert sync.derive_status(types) == expected


def test_status_membership_round_trips():
    """Every pushed membership derives back to the pushed status (archived keeps Completed untouched)."""
    for status in ("to_read", "reading", "done"):
        members = {t for t, want in sync.STATUS_MEMBERSHIP[status].items() if want}
        assert sync.derive_status(members) == status


# ------------------------------------------------------------------------------------------------
# pull
# ------------------------------------------------------------------------------------------------
def test_first_sync_mirrors_library(bridge, hermetic):
    result = sync_ok()
    assert result == {"folders": N_FOLDERS, "papers": N_PAPERS, "new": N_PAPERS, "status_changes": 0, "vanished": 0}
    assert len(bridge.sessions) == 1 and bridge.sessions[0] == [(ALPHAXIV_PREFIX + "list_library", {"include_papers": True})]
    c = db.conn()
    assert c.execute("SELECT count(*) FROM folders").fetchone()[0] == N_FOLDERS
    p = row(WTR_AND_RL)
    assert p["status"] == "to_read" and p["remote_status"] == "to_read" and p["in_alphaxiv"] == 1
    assert p["source"] == "alphaxiv" and p["alphaxiv_id"] == WTR_AND_RL and p["arxiv_id"] == WTR_AND_RL
    assert folders_of(WTR_AND_RL) == {WTR, RL}
    priv = row("ax:" + PRIVATE)
    assert priv["arxiv_id"] is None and priv["alphaxiv_id"] == PRIVATE and priv["status"] == "to_read"
    assert priv["title"] == PRIVATE_TITLE
    assert priv["published_date"] == PRIVATE_DATE and folders_of("ax:" + PRIVATE) == {PRIVATE_FOLDER}
    hosted = row("ax:" + HOSTED)
    assert hosted["arxiv_id"] is None and hosted["alphaxiv_id"] == HOSTED and len(folders_of("ax:" + HOSTED)) == 2
    assert c.execute("SELECT count(*) FROM paper_events WHERE kind='added' AND origin='alphaxiv_sync'").fetchone()[0] == N_PAPERS
    assert outbox() == []
    assert "enrich" in hermetic
    # papers API sees the folders
    summary = papers.get_summaries([WTR_AND_RL])[WTR_AND_RL]
    assert {f.name for f in summary.folders} == {"Want to read", RL_NAME}


def test_second_sync_applies_remote_changes(bridge):
    sync_ok()
    # local edits
    papers.set_status(CUSTOM_ONLY, "archived", origin="ui")       # local-only change, pushed later (pending op)
    papers.set_status(WTR_ONLY_B, "done", origin="ui")         # pending op; remote will also change
    for o in outbox():                                            # keep only the second as pending
        if o["paper_id"] == CUSTOM_ONLY:
            db.conn().execute("UPDATE alphaxiv_outbox SET status='done' WHERE id=?", (o["id"],))
    tags_before = row(WTR_ONLY)["tags"]
    # remote edits
    bridge.take("default-to-read", WTR_ONLY)
    bridge.put("default-reading", WTR_ONLY)                      # → reading
    bridge.put("default-completed", WTR_AND_RL)                  # → done (still in WTR too)
    bridge.take("default-to-read", WTR_ONLY_B)
    bridge.put("default-reading", WTR_ONLY_B)                  # remote says reading, local pending done
    bridge.library["folders"] = [f for f in bridge.library["folders"] if f["name"] != DATASETS_NAME]
    bridge.put(RL_NAME, "2612.00001", title="Brand new")         # new paper
    bridge.take("default-to-read", WTR_VANISHES)                 # vanishes entirely

    result = sync_ok()
    assert result["folders"] == N_FOLDERS - 1 and result["new"] == 1 and result["status_changes"] == 2
    assert row(WTR_ONLY)["status"] == "reading" and row(WTR_ONLY)["remote_status"] == "reading"
    assert row(WTR_ONLY)["tags"] == tags_before
    assert folders_of(WTR_ONLY) == {READING}
    assert row(WTR_AND_RL)["status"] == "done" and folders_of(WTR_AND_RL) == {WTR, RL, DONE}
    # pending local change wins, but the new remote state is remembered
    assert row(WTR_ONLY_B)["status"] == "done" and row(WTR_ONLY_B)["remote_status"] == "reading"
    # archived locally, remote unchanged (still in a custom folder) → stays archived
    assert row(CUSTOM_ONLY)["status"] == "archived"
    new = row("2612.00001")
    assert new["status"] == "to_read" and new["title"] == "Brand new" and new["in_alphaxiv"] == 1
    # deleted folder's papers vanished (unless also elsewhere)
    assert row(DATASETS_ONLY)["in_alphaxiv"] == 0 and row(DATASETS_ONLY)["remote_status"] is None
    assert row(DATASETS_ONLY)["status"] == "to_read"                    # never deleted or changed locally
    assert row(WTR_VANISHES)["in_alphaxiv"] == 0
    assert result["vanished"] == N_DATASETS + 1  # the deleted folder's papers + 1 removed from Want to read
    ev = db.conn().execute(
        "SELECT from_value, to_value, origin FROM paper_events WHERE paper_id=? AND kind='status' ORDER BY id DESC",
        (WTR_ONLY,)).fetchone()
    assert dict(ev) == {"from_value": "to_read", "to_value": "reading", "origin": "alphaxiv_sync"}
    # sync never pushes
    assert [o["paper_id"] for o in outbox() if o["status"] == "pending"] == [WTR_ONLY_B]


def test_sync_does_not_invent_reading_dates(bridge):
    """What the first sync finds in Completed/Reading was not finished/started today; a move seen between
    two pulls is recent activity and is stamped."""
    papers.upsert_paper({"arxiv_id": CUSTOM_ONLY, "title": "Known locally"}, origin="ui", status="to_read")
    bridge.put("default-completed", "2612.00001", title="Finished long ago")
    bridge.put("default-completed", CUSTOM_ONLY)
    bridge.put("default-reading", "2612.00002", title="Being read")
    sync_ok()
    new_done, new_reading, known = row("2612.00001"), row("2612.00002"), row(CUSTOM_ONLY)
    assert new_done["status"] == "done" and new_done["finished_at"] is None
    assert new_reading["status"] == "reading" and new_reading["started_at"] is None
    assert known["status"] == "done" and known["finished_at"] is None and known["remote_status"] == "done"
    # later, a paper moves to Completed on alphaXiv between two pulls
    bridge.take("default-to-read", WTR_ONLY)
    bridge.put("default-completed", WTR_ONLY)
    assert sync_ok()["status_changes"] == 1
    assert row(WTR_ONLY)["status"] == "done" and row(WTR_ONLY)["finished_at"]


def test_inbox_paper_completed_on_alphaxiv_after_first_sync_is_stamped(bridge):
    """A brief pick never on alphaXiv (remote_status NULL) that the user completes there between two
    pulls is recent reading activity, not a first-sync snapshot: it gets finished_at."""
    sync_ok()
    papers.upsert_paper({"arxiv_id": "2612.00009", "source": "brief"}, origin="brief", status="inbox")
    papers.upsert_paper({"arxiv_id": "2612.00010", "source": "brief"}, origin="brief", status="inbox")
    assert row("2612.00009")["remote_status"] is None
    bridge.put("default-completed", "2612.00009")
    bridge.put("default-reading", "2612.00010")
    sync_ok()
    done, reading = row("2612.00009"), row("2612.00010")
    assert done["status"] == "done" and done["finished_at"] is not None
    assert reading["status"] == "reading" and reading["started_at"] is not None


def test_sync_promotes_inbox_papers_found_in_alphaxiv(bridge):
    papers.upsert_paper({"arxiv_id": WTR_ONLY, "title": "From a brief", "source": "brief"}, origin="brief", status="inbox")
    result = sync_ok()
    assert result["new"] == N_PAPERS - 1 and result["status_changes"] == 1
    p = row(WTR_ONLY)
    assert p["status"] == "to_read" and p["source"] == "brief" and p["title"] == "From a brief"


def test_unchanged_remote_does_not_override_local_status(bridge):
    sync_ok()
    papers.set_status(WTR_ONLY, "reading", origin="ui")
    db.conn().execute("UPDATE alphaxiv_outbox SET status='failed'")   # push failed for good
    result = sync_ok()
    assert result["status_changes"] == 0 and row(WTR_ONLY)["status"] == "reading"


def test_truncated_folder_does_not_mark_vanished(bridge, caplog):
    sync_ok()
    wtr = bridge.folder("default-to-read")
    wtr["papers"] = wtr["papers"][:5]
    wtr["papers_truncated"] = True
    job = run_job("alphaxiv_sync")
    assert job["status"] == "succeeded" and job["result"]["vanished"] == 0
    assert "incomplete" in job["log"] and "Want to read" in job["log"]
    assert row(WTR_ONLY)["in_alphaxiv"] == 1 and WTR in folders_of(WTR_VANISHES)  # membership kept


def test_sync_refuses_listing_without_default_folders(bridge):
    sync_ok()
    bridge.library["folders"] = [f for f in bridge.library["folders"] if f["type"] == "custom"]
    job = run_job("alphaxiv_sync")
    assert job["status"] == "failed" and "default folders" in job["error"]
    assert db.conn().execute("SELECT count(*) FROM folders").fetchone()[0] == N_FOLDERS
    assert row(WTR_ONLY)["in_alphaxiv"] == 1


def test_sync_connector_error_fails_job(fake_claude):
    fake_claude.queue(ClaudeRun(ok=False, mcp_status={"claude.ai Alphaxiv": "needs-auth"}))
    job = run_job("alphaxiv_sync")
    assert job["status"] == "failed" and "alphaXiv connector unavailable" in job["error"]


def test_sync_chains_interests_seed_when_empty(bridge, hermetic, monkeypatch):
    monkeypatch.setitem(jobs._registry, "interests_seed", jobs.JobSpec("interests_seed", lambda ctx: None, "t"))
    sync_ok()
    assert "interests_seed" in hermetic
    hermetic.clear()
    now = db.now_iso()
    db.conn().execute("INSERT INTO interests(label, source, created_at, updated_at) VALUES ('RL', 'manual', ?, ?)", (now, now))
    sync_ok()
    assert "interests_seed" not in hermetic and "enrich" not in hermetic   # nothing new either


# ------------------------------------------------------------------------------------------------
# push
# ------------------------------------------------------------------------------------------------
def push_ok(bridge: Bridge) -> dict:
    before = len(bridge.sessions)
    job = run_job("alphaxiv_outbox")
    assert job["status"] == "succeeded", job["error"]
    job["result"]["_sessions"] = len(bridge.sessions) - before
    return job["result"]


def test_push_reading_moves_between_default_folders(bridge):
    sync_ok()
    papers.set_status(WTR_AND_RL, "reading")
    n = len(bridge.sessions)
    res = push_ok(bridge)
    assert res["_sessions"] == 2 and res["done"] == 1 and res["calls"] == 2 and res["sessions"] == 2
    # saves + a membership check, then the removals the check calls for
    assert bridge.sessions[n:] == [[save(READING, WTR_AND_RL), check(WTR_AND_RL)], [remove(WTR, WTR_AND_RL)]]
    assert folders_of(WTR_AND_RL) == {READING, RL}
    assert bridge.folders_of(WTR_AND_RL) == {"default-reading", RL_NAME}
    p = row(WTR_AND_RL)
    assert p["remote_status"] == "reading" and p["in_alphaxiv"] == 1
    op = outbox()[0]
    assert op["status"] == "done" and op["attempts"] == 1 and op["last_error"] is None
    # the next pull sees no remote change
    assert sync_ok()["status_changes"] == 0 and row(WTR_AND_RL)["status"] == "reading"


def test_push_done_and_back_to_reading(bridge):
    sync_ok()
    papers.set_status(WTR_ONLY, "done")
    n = len(bridge.sessions)
    push_ok(bridge)
    assert bridge.sessions[n:] == [[save(DONE, WTR_ONLY), check(WTR_ONLY)], [remove(WTR, WTR_ONLY)]]
    papers.set_status(WTR_ONLY, "reading")
    n = len(bridge.sessions)
    push_ok(bridge)
    # re-reading must leave Completed, otherwise alphaXiv would still imply 'done'
    assert bridge.sessions[n:] == [[save(READING, WTR_ONLY), check(WTR_ONLY)], [remove(DONE, WTR_ONLY)]]
    assert folders_of(WTR_ONLY) == {READING} and row(WTR_ONLY)["remote_status"] == "reading"


def test_push_archived(bridge):
    sync_ok()
    papers.set_status(WTR_ONLY, "archived")       # only in Want to read → leaves alphaXiv
    papers.set_status(WTR_AND_RL, "archived")     # stays in its custom folder
    papers.set_status(CUSTOM_ONLY, "archived")    # nothing to remove → no call at all
    n = len(bridge.sessions)
    res = push_ok(bridge)
    assert res["done"] == 3 and res["calls"] == 1
    assert bridge.sessions[n:] == [
        [check(WTR_ONLY, WTR_AND_RL, CUSTOM_ONLY)],
        [remove(WTR, WTR_ONLY, WTR_AND_RL)],
    ]
    assert row(WTR_ONLY)["in_alphaxiv"] == 0 and row(WTR_ONLY)["remote_status"] is None
    assert row(WTR_AND_RL)["remote_status"] == "to_read" and folders_of(WTR_AND_RL) == {RL}
    assert row(CUSTOM_ONLY)["remote_status"] == "to_read"
    # pull after the push (remote reflects it): archived papers stay archived
    result = sync_ok()
    assert result["status_changes"] == 0
    assert {row(p)["status"] for p in (WTR_ONLY, WTR_AND_RL, CUSTOM_ONLY)} == {"archived"}
    # ...until the user re-adds one on alphaXiv
    bridge.put("default-to-read", WTR_ONLY)
    assert sync_ok()["status_changes"] == 1 and row(WTR_ONLY)["status"] == "to_read"


def test_push_new_local_papers_and_private_ids(bridge):
    sync_ok()
    papers.upsert_paper({"arxiv_id": "2612.00042", "title": "New local"}, origin="ui", status="to_read")
    papers.push_status_if_enabled("2612.00042")
    papers.set_status("ax:" + PRIVATE, "reading")
    papers.set_status("ax:" + HOSTED, "done")
    n = len(bridge.sessions)
    push_ok(bridge)
    assert bridge.sessions[n:] == [
        [save(WTR, "2612.00042"), save(READING, PRIVATE), save(DONE, HOSTED), check("2612.00042", PRIVATE, HOSTED)],
        [remove(WTR, HOSTED)],
    ]
    assert row("2612.00042")["in_alphaxiv"] == 1 and folders_of("2612.00042") == {WTR}
    assert folders_of("ax:" + PRIVATE) == {READING, PRIVATE_FOLDER} and row("ax:" + PRIVATE)["remote_status"] == "reading"


def test_push_batches_and_chunks(bridge, monkeypatch):
    sync_ok()
    ids = [f"2612.{i:05d}" for i in range(60)]
    for pid in ids:
        papers.upsert_paper({"arxiv_id": pid, "title": pid}, origin="ui", status="reading")
        papers.push_status_if_enabled(pid)
    res = push_ok(bridge)   # default: ≤50 ops per session → 2 sessions
    assert res["_sessions"] == 2 and res["done"] == 60
    saves = bridge.calls_of("save_papers_to_folder")
    assert [len(a["paper_ids_or_urls"]) for _, a in saves] == [50, 10]
    assert bridge.calls_of("remove_papers_from_folder") == []          # none were in WTR/Completed
    # within one session, more than 50 papers for one folder are split into calls of ≤50
    monkeypatch.setattr(sync, "BATCH_OPS", 500)
    for pid in ids:
        papers.set_status(pid, "done")
    n = len(bridge.sessions)
    res = push_ok(bridge)
    assert res["_sessions"] == 2
    shape = [[(name.removeprefix(ALPHAXIV_PREFIX), a.get("folder_id"), len(a["paper_ids_or_urls"])) for name, a in s]
             for s in bridge.sessions[n:]]
    assert shape == [
        [("save_papers_to_folder", DONE, 50), ("save_papers_to_folder", DONE, 10),
         ("list_library", None, 50), ("list_library", None, 10)],
        [("remove_papers_from_folder", READING, 50), ("remove_papers_from_folder", READING, 10)],
    ]
    assert fake_session_tools(bridge, n + 1) == [ALPHAXIV_PREFIX + "remove_papers_from_folder"]


def fake_session_tools(bridge: Bridge, n: int) -> list[str]:
    return list(dict.fromkeys(name for name, _ in bridge.sessions[n]))


def test_push_skips_inbox_and_papers_without_ids(bridge):
    sync_ok()
    pid, _ = papers.upsert_paper({"url": "https://example.com/paper.pdf", "title": "Blog"}, origin="ui")
    papers.enqueue_alphaxiv(pid, "set_status", {"status": "to_read"}, submit=False)
    papers.enqueue_alphaxiv(WTR_ONLY, "set_status", {"status": "inbox"}, submit=False)
    papers.enqueue_alphaxiv(WTR_ONLY, "rename", {}, submit=False)
    n = len(bridge.sessions)
    res = push_ok(bridge)
    assert len(bridge.sessions) == n and res["calls"] == 0
    ops = {(o["paper_id"], o["op"]): o for o in outbox()}
    assert ops[(pid, "set_status")]["status"] == "done" and "no arXiv or alphaXiv id" in ops[(pid, "set_status")]["last_error"]
    assert ops[(WTR_ONLY, "set_status")]["status"] == "done"
    assert ops[(WTR_ONLY, "rename")]["status"] == "failed" and "unknown operation" in ops[(WTR_ONLY, "rename")]["last_error"]


def test_push_folder_ops(bridge):
    sync_ok()
    papers.enqueue_alphaxiv(WTR_ONLY, "add_to_folder", {"folder_id": RL}, submit=False)
    papers.enqueue_alphaxiv(WTR_AND_RL, "remove_from_folder", {"folder_id": RL}, submit=False)
    papers.enqueue_alphaxiv(CUSTOM_ONLY, "remove_from_folder", {"folder_id": RL}, submit=False)  # not in it: no-op
    n = len(bridge.sessions)
    push_ok(bridge)
    assert bridge.sessions[n:] == [
        [save(RL, WTR_ONLY), check(WTR_AND_RL, CUSTOM_ONLY)],
        [remove(RL, WTR_AND_RL)],
    ]
    assert folders_of(WTR_ONLY) == {WTR, RL} and folders_of(WTR_AND_RL) == {WTR}
    assert all(o["status"] == "done" for o in outbox())


def test_push_per_call_error_retries_then_fails(bridge):
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    papers.set_status(WTR_AND_RL, "done")
    bridge.on("save_papers_to_folder",
              lambda a: ("Folder is locked", True) if a["folder_id"] == READING else _save(bridge, a))
    res = push_ok(bridge)
    assert res["done"] == 1 and res["retrying"] == 1
    ops = {o["paper_id"]: o for o in outbox()}
    assert ops[WTR_AND_RL]["status"] == "done"
    failed = ops[WTR_ONLY]
    assert failed["status"] == "pending" and failed["attempts"] == 1 and "Folder is locked" in failed["last_error"]
    # its save failed, so it was not removed from Want to read either: never in no folder at all
    assert remove(WTR, WTR_ONLY) not in [c for s in bridge.sessions for c in s]
    assert folders_of(WTR_ONLY) == {WTR} and bridge.folders_of(WTR_ONLY) == {"default-to-read"}
    assert row(WTR_ONLY)["remote_status"] == "to_read"
    for _ in range(4):
        push_ok(bridge)
    op = {o["paper_id"]: o for o in outbox()}[WTR_ONLY]
    assert op["status"] == "failed" and op["attempts"] == sync.MAX_ATTEMPTS
    assert bridge.folders_of(WTR_ONLY) == {"default-to-read"}   # still bookmarked on alphaXiv
    n = len(bridge.sessions)
    assert push_ok(bridge)["processed"] == 0 and len(bridge.sessions) == n
    # the next pull keeps it: in_alphaxiv, and the local status stands (alphaXiv didn't change)
    assert sync_ok()["vanished"] == 0
    assert row(WTR_ONLY)["in_alphaxiv"] == 1 and row(WTR_ONLY)["status"] == "reading"


def test_push_failed_save_then_success_moves_the_paper(bridge):
    """A save that fails once is retried with the removal on the next run."""
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    bridge.on("save_papers_to_folder", lambda a: ("Temporarily unavailable", True))
    push_ok(bridge)
    assert bridge.folders_of(WTR_ONLY) == {"default-to-read"}
    bridge.on("save_papers_to_folder", lambda a: _save(bridge, a))
    res = push_ok(bridge)
    assert res["done"] == 1
    assert bridge.folders_of(WTR_ONLY) == {"default-reading"} and folders_of(WTR_ONLY) == {READING}
    assert row(WTR_ONLY)["remote_status"] == "reading"


def test_push_session_failure_counts_attempts(bridge, fake_claude):
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    fake_claude.queue(ClaudeRun(ok=False, mcp_status={"claude.ai Alphaxiv": "failed"}))
    job = run_job("alphaxiv_outbox")
    assert job["status"] == "failed" and "connector unavailable" in job["error"]
    op = outbox()[0]
    assert op["status"] == "pending" and op["attempts"] == 1 and "connector" in op["last_error"]
    assert folders_of(WTR_ONLY) == {WTR}


def test_push_when_claude_is_busy_keeps_ops_pending_without_an_attempt(bridge, fake_claude):
    """Every claude slot taken (e.g. by the brief) is not a failure of the op: it stays pending, uncounted."""
    from research_assist.claude_cli import ClaudeBusy

    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    for _ in range(sync.MAX_ATTEMPTS + 1):
        fake_claude.queue(ClaudeBusy("claude is busy"))
        job = run_job("alphaxiv_outbox")
        assert job["status"] == "failed" and "busy" in job["error"]
    op = outbox()[0]
    assert op["status"] == "pending" and op["attempts"] == 0 and "busy" in op["last_error"]
    assert folders_of(WTR_ONLY) == {WTR}


def test_push_syncs_first_when_default_folders_unknown(bridge):
    papers.upsert_paper({"arxiv_id": WTR_ONLY, "title": "x"}, origin="ui", status="reading")
    papers.push_status_if_enabled(WTR_ONLY)
    res = push_ok(bridge)
    assert res["_sessions"] == 3 and res["done"] == 1
    assert bridge.sessions[0] == [(ALPHAXIV_PREFIX + "list_library", {"include_papers": True})]
    # the pull skipped the pending paper; the push then moved it
    assert bridge.sessions[1:] == [[save(READING, WTR_ONLY), check(WTR_ONLY)], [remove(WTR, WTR_ONLY)]]
    assert row(WTR_ONLY)["status"] == "reading" and row(WTR_ONLY)["remote_status"] == "reading"


def test_push_cancelled_when_two_way_sync_off(bridge):
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    db.update_settings({"alphaxiv_two_way_sync": False})
    n = len(bridge.sessions)
    job = run_job("alphaxiv_outbox")
    assert job["status"] == "succeeded" and job["result"]["cancelled"] == 1 and len(bridge.sessions) == n
    assert outbox()[0]["status"] == "superseded"
    papers.set_status(WTR_AND_RL, "reading")
    assert len(outbox()) == 1   # nothing enqueued while off


def test_plan_outbox_uses_latest_op_per_folder(bridge):
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    papers.enqueue_alphaxiv(WTR_ONLY, "add_to_folder", {"folder_id": WTR}, submit=False)   # later op wins for WTR
    pending = [o for o in outbox() if o["status"] == "pending"]
    plan = sync.plan_outbox(pending, sync._default_folder_ids())
    assert sorted((c.tool, c.folder_id, tuple(r for _, r in c.items)) for c in plan.saves) == sorted([
        ("save_papers_to_folder", READING, (WTR_ONLY,)), ("save_papers_to_folder", WTR, (WTR_ONLY,)),
    ])
    assert plan.unwanted == {WTR_ONLY: [DONE]}
    assert sorted(plan.ops_by_paper[WTR_ONLY]) == sorted(o["id"] for o in pending)


def test_status_change_end_to_end_via_set_status(bridge, monkeypatch):
    """papers.set_status → enqueue → outbox job (inline) → alphaXiv calls."""
    sync_ok()
    monkeypatch.setattr(papers, "submit_outbox", lambda: jobs.submit("alphaxiv_outbox", trigger="chain"))
    papers.set_status(WTR_ONLY, "done")
    assert writes(bridge)[-2:] == [
        ("save_papers_to_folder", {"paper_ids_or_urls": [WTR_ONLY], "folder_id": DONE}),
        ("remove_papers_from_folder", {"paper_ids_or_urls": [WTR_ONLY], "folder_id": WTR}),
    ]
    assert outbox()[0]["status"] == "done"


# ------------------------------------------------------------------------------------------------
# push: stale mirror, partial failures, concurrent deletes (review fixes)
# ------------------------------------------------------------------------------------------------
def test_push_removes_folders_added_on_alphaxiv_since_the_last_pull(bridge):
    """The mirror says Reading, but the paper was also marked Completed on alphaXiv since the last pull:
    the push still leaves alphaXiv implying the pushed status, so the next pull keeps the local change."""
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    push_ok(bridge)
    bridge.put("default-completed", WTR_ONLY)         # on the phone; not pulled yet
    assert folders_of(WTR_ONLY) == {READING}          # the mirror doesn't know
    papers.set_status(WTR_ONLY, "to_read")            # the app still shows reading; the user shelves it
    n = len(bridge.sessions)
    push_ok(bridge)
    assert bridge.sessions[n:] == [[save(WTR, WTR_ONLY), check(WTR_ONLY)],
                                   [remove(READING, WTR_ONLY), remove(DONE, WTR_ONLY)]]
    assert bridge.folders_of(WTR_ONLY) == {"default-to-read"}
    assert folders_of(WTR_ONLY) == {WTR} and row(WTR_ONLY)["remote_status"] == "to_read"
    assert sync_ok()["status_changes"] == 0 and row(WTR_ONLY)["status"] == "to_read"
    events = db.conn().execute(
        "SELECT to_value, origin FROM paper_events WHERE paper_id = ? AND kind = 'status' ORDER BY id", (WTR_ONLY,)
    ).fetchall()
    assert [tuple(e) for e in events][-1] == ("to_read", "ui")


def test_push_archived_records_alphaxivs_real_membership(bridge):
    """Archiving leaves Completed alone; a Completed membership the mirror missed becomes remote_status,
    so the next pull doesn't read it as a remote change and un-archive the paper."""
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    push_ok(bridge)
    bridge.put("default-completed", WTR_ONLY)
    papers.set_status(WTR_ONLY, "archived")
    push_ok(bridge)
    assert bridge.folders_of(WTR_ONLY) == {"default-completed"}
    assert folders_of(WTR_ONLY) == {DONE} and row(WTR_ONLY)["remote_status"] == "done"
    assert sync_ok()["status_changes"] == 0 and row(WTR_ONLY)["status"] == "archived"


def test_push_falls_back_to_the_mirror_when_alphaxiv_does_not_report_a_paper(bridge):
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    bridge.on("list_library", lambda a: json.dumps({"folders": [], "paper_membership": []})
              if "paper_ids_or_urls" in a else json.dumps(bridge.library))
    job = run_job("alphaxiv_outbox")
    assert job["status"] == "succeeded" and "using the last synced membership" in job["log"]
    assert bridge.folders_of(WTR_ONLY) == {"default-reading"} and folders_of(WTR_ONLY) == {READING}


def test_parse_membership_reads_the_recorded_result(fixture_text):
    text = fixture_text("list_library_membership.json")
    ok = ToolCall(id="t1", name=ALPHAXIV_PREFIX + "list_library", input={}, result_text=text)
    refs = {MEMBERSHIP_PAPER: MEMBERSHIP_PAPER, "2001.00001": "2001.00001", "2610.99999": "2610.99999"}
    assert sync._parse_membership([ok], refs) == {
        MEMBERSHIP_PAPER: {FOUNDATION_MODELS},                    # in "Foundation Models"
        "2001.00001": set(),                                      # in no folder
    }
    err = ToolCall(id="t2", name=ALPHAXIV_PREFIX + "list_library", input={}, result_text=text, is_error=True)
    junk = ToolCall(id="t3", name=ALPHAXIV_PREFIX + "list_library", input={}, result_text="not json")
    assert sync._parse_membership([err, junk], refs) == {}
    # private uploads are matched by uuid whatever the case or an "ax:" prefix
    priv = ToolCall(id="t4", name=ALPHAXIV_PREFIX + "list_library", input={}, result_text=json.dumps(
        {"paper_membership": [{"universal_paper_id": PRIVATE.upper(), "in_folders": [{"folder_id": PRIVATE_FOLDER}]}]}))
    assert sync._parse_membership([priv], {"ax:" + PRIVATE: PRIVATE}) == {"ax:" + PRIVATE: {PRIVATE_FOLDER}}


def test_removal_session_failure_keeps_the_saves_and_retries(bridge, monkeypatch):
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    real = alphaxiv.call_tools

    def flaky(calls, **kw):
        if any(name == "remove_papers_from_folder" for name, _ in calls):
            raise alphaxiv.AlphaxivUnavailable("connector went away")
        return real(calls, **kw)

    monkeypatch.setattr(alphaxiv, "call_tools", flaky)
    res = push_ok(bridge)
    assert res["retrying"] == 1
    op = outbox()[0]
    assert op["status"] == "pending" and op["attempts"] == 1 and "connector went away" in op["last_error"]
    assert folders_of(WTR_ONLY) == {WTR, READING}        # the save is mirrored
    monkeypatch.setattr(alphaxiv, "call_tools", real)
    assert push_ok(bridge)["done"] == 1
    assert bridge.folders_of(WTR_ONLY) == {"default-reading"} and row(WTR_ONLY)["remote_status"] == "reading"


def test_paper_deleted_while_its_push_is_in_flight(bridge):
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")
    papers.set_status(WTR_AND_RL, "reading")

    def save_then_user_deletes(a):
        papers.delete_paper(WTR_ONLY)    # the user deletes it during the claude session
        return _save(bridge, a)

    bridge.on("save_papers_to_folder", save_then_user_deletes)
    res = push_ok(bridge)
    assert row(WTR_ONLY) is None and folders_of(WTR_ONLY) == set()
    ops = outbox()
    assert [o["paper_id"] for o in ops] == [WTR_AND_RL] and ops[0]["status"] == "done"
    assert folders_of(WTR_AND_RL) == {READING, RL} and row(WTR_AND_RL)["remote_status"] == "reading"
    assert res["failed"] == 0 and res["retrying"] == 0


def test_unexpected_push_error_counts_an_attempt(bridge, monkeypatch):
    sync_ok()
    papers.set_status(WTR_ONLY, "reading")

    def boom(*a, **kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(sync, "_apply_results", boom)
    job = run_job("alphaxiv_outbox")
    assert job["status"] == "failed" and "disk full" in job["error"]
    op = outbox()[0]
    assert op["status"] == "pending" and op["attempts"] == 1 and op["last_error"] == "RuntimeError: disk full"
