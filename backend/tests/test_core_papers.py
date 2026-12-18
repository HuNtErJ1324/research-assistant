"""papers.py: ids, upsert/merge, status transitions, edits, events, outbox, summaries/detail."""

from __future__ import annotations

import pytest

from research_assist import arxiv, db, jobs, papers
from research_assist.models import BulkPatch, PaperPatch

REAL_SUBMIT_OUTBOX = papers.submit_outbox


@pytest.fixture(autouse=True)
def guard(monkeypatch, fake_claude):
    """Never run a real outbox push from these tests; record submissions instead."""
    submitted: list[int] = []
    monkeypatch.setattr(papers, "submit_outbox", lambda: submitted.append(1))
    return submitted


@pytest.fixture
def metas(fixture_text):
    return {m.arxiv_id: m for m in arxiv.parse_feed(fixture_text("arxiv_query.xml"))}


def add(metas, aid="2501.12948", status="to_read", **extra):
    return papers.upsert_paper({**papers.fields_from_meta(metas[aid]), "source": "import", **extra},
                               origin="import", status=status)


def outbox():
    return [dict(r) for r in db.conn().execute("SELECT op, paper_id, args, status FROM alphaxiv_outbox ORDER BY id")]


def test_paper_id_for():
    assert papers.paper_id_for(arxiv_id="arXiv:2501.12948v2") == "2501.12948"
    assert papers.paper_id_for(alphaxiv_id="2501.12948") == "2501.12948"
    assert papers.paper_id_for(alphaxiv_id="8f3a-uuid") == "ax:8f3a-uuid"
    assert papers.paper_id_for(alphaxiv_id="ax:8f3a-uuid") == "ax:8f3a-uuid"
    assert papers.paper_id_for(url="https://arxiv.org/abs/hep-th/9901001v1") == "hep-th/9901001"
    pid = papers.paper_id_for(url="https://example.com/paper.pdf")
    assert pid.startswith("url:") and len(pid) == 16
    with pytest.raises(ValueError):
        papers.paper_id_for()


def test_normalize_tags():
    assert papers.normalize_tags([" RL ", "rl", "#Reasoning", "", "long   context", 3]) == ["rl", "reasoning", "long context"]


def test_insert_sets_canonical_urls_and_event(metas):
    pid, created = add(metas, tags=["RL", "rl "], priority=2)
    assert (pid, created) == ("2501.12948", True)
    p = papers.get_paper(pid)
    assert p["url"] == "https://www.alphaxiv.org/abs/2501.12948"
    assert p["pdf_url"] == "https://arxiv.org/pdf/2501.12948"
    assert p["tags"] == ["rl"] and p["priority"] == 2 and p["authors"][0] == "DeepSeek-AI"
    assert p["metadata_fetched_at"] and p["started_at"] is None
    d = papers.get_detail(pid)
    assert [(e.kind, e.to_value, e.origin) for e in d.events] == [("added", "to_read", "import")]


def test_merge_fills_missing_never_blanks_or_touches_user_fields(metas):
    pid, _ = papers.upsert_paper(
        {"arxiv_id": "2501.12948", "title": "", "source": "alphaxiv", "tags": ["mine"], "notes": "my notes"},
        origin="alphaxiv_sync", status="reading",
    )
    assert papers.get_paper(pid)["title"] == "2501.12948"     # placeholder until metadata arrives
    # a discover excerpt fills the empty abstract but does not override the user's state
    papers.upsert_paper({"arxiv_id": pid, "title": "DeepSeek R1", "abstract": "excerpt...", "orgs": ["DeepSeek"],
                         "tags": ["other"], "notes": "", "source": "discover"}, origin="brief", status="inbox")
    p = papers.get_paper(pid)
    assert p["title"] == "DeepSeek R1" and p["abstract"] == "excerpt..." and p["orgs"] == ["DeepSeek"]
    assert p["status"] == "reading" and p["tags"] == ["mine"] and p["notes"] == "my notes" and p["source"] == "alphaxiv"
    # non-arXiv merges never blank existing values
    papers.upsert_paper({"arxiv_id": pid, "title": "", "abstract": "", "authors": []}, origin="system")
    assert papers.get_paper(pid)["abstract"] == "excerpt..."
    # fresh arXiv metadata is authoritative for bibliographic fields
    _, created = add(metas)
    p = papers.get_paper(pid)
    assert not created
    assert p["title"].startswith("DeepSeek-R1: Incentivizing") and p["abstract"].startswith("General reasoning")
    assert p["status"] == "reading" and p["tags"] == ["mine"] and p["notes"] == "my notes"


def test_upsert_promotes_inbox_only_when_status_given(metas):
    pid, _ = add(metas, status="inbox")
    papers.upsert_paper({"arxiv_id": pid}, origin="brief")
    assert papers.get_paper(pid)["status"] == "inbox"
    papers.upsert_paper({"arxiv_id": pid, "tags": ["new"], "priority": 3}, origin="ui", status="to_read")
    p = papers.get_paper(pid)
    assert p["status"] == "to_read" and p["tags"] == ["new"] and p["priority"] == 3
    papers.upsert_paper({"arxiv_id": pid}, origin="ui", status="done")   # not inbox any more → unchanged
    assert papers.get_paper(pid)["status"] == "to_read"
    assert outbox() == []    # upsert never pushes; callers decide


def test_upsert_remote_state_fields(metas):
    pid, _ = add(metas)
    papers.upsert_paper({"arxiv_id": pid, "in_alphaxiv": True, "remote_status": "reading"}, origin="alphaxiv_sync")
    p = papers.get_paper(pid)
    assert p["in_alphaxiv"] == 1 and p["remote_status"] == "reading"


def test_status_transitions_timestamps_events_and_push(metas, guard):
    pid, _ = add(metas)
    papers.set_status(pid, "reading")
    p1 = papers.get_paper(pid)
    assert p1["status"] == "reading" and p1["started_at"] and p1["finished_at"] is None
    db.conn().execute("UPDATE papers SET started_at = '2020-01-01T00:00:00Z' WHERE id = ?", (pid,))
    papers.set_status(pid, "done")
    papers.set_status(pid, "reading")
    p2 = papers.get_paper(pid)
    assert p2["started_at"] == "2020-01-01T00:00:00Z"    # first time reading is kept
    assert p2["finished_at"]
    papers.set_status(pid, "reading")                    # same status: no-op
    kinds = [(e.kind, e.from_value, e.to_value) for e in papers.get_detail(pid).events]
    assert kinds[:3] == [("status", "done", "reading"), ("status", "reading", "done"), ("status", "to_read", "reading")]
    ops = outbox()
    assert [o["status"] for o in ops] == ["superseded", "superseded", "pending"]
    assert ops[-1]["args"] == '{"status":"reading"}'
    assert len(guard) == 3


def test_set_status_from_sync_or_with_two_way_off_does_not_push(metas, guard):
    pid, _ = add(metas)
    papers.set_status(pid, "reading", origin="alphaxiv_sync")
    db.update_settings({"alphaxiv_two_way_sync": False})
    papers.set_status(pid, "done")
    assert outbox() == [] and guard == []
    with pytest.raises(LookupError):
        papers.set_status("nope", "done")
    with pytest.raises(ValueError):
        papers.set_status(pid, "bogus")


def test_set_status_skips_push_for_papers_without_remote_id(guard):
    pid, _ = papers.upsert_paper({"url": "https://example.com/x.pdf", "title": "Some paper"}, origin="ui")
    papers.set_status(pid, "reading")
    assert outbox() == [] and guard == []


def test_enqueue_alphaxiv_supersedes_and_submits_when_registered(metas, monkeypatch):
    monkeypatch.setattr(papers, "submit_outbox", REAL_SUBMIT_OUTBOX)   # real one, recording jobs.submit
    submitted: list[str] = []
    monkeypatch.setattr(jobs, "submit", lambda kind, *a, **k: submitted.append(kind) or 1)
    pid, _ = add(metas)
    monkeypatch.setattr(jobs, "registered_kinds", lambda: {})
    papers.enqueue_alphaxiv(pid, "set_status", {"status": "to_read"})
    assert submitted == []
    monkeypatch.setattr(jobs, "registered_kinds", lambda: {"alphaxiv_outbox": "push"})
    papers.enqueue_alphaxiv(pid, "set_status", {"status": "done"})
    papers.enqueue_alphaxiv(pid, "add_to_folder", {"folder_id": "f1"})
    assert submitted == ["alphaxiv_outbox", "alphaxiv_outbox"]
    assert [(o["op"], o["status"]) for o in outbox()] == [
        ("set_status", "superseded"), ("set_status", "pending"), ("add_to_folder", "pending")]


def test_update_paper(metas):
    pid, _ = add(metas)
    d = papers.update_paper(pid, PaperPatch(priority=2, rating=4, tags=["B", "a", "b"], notes="  note", est_minutes=30))
    assert (d.priority, d.rating, d.tags, d.notes, d.has_notes, d.est_minutes) == (2, 4, ["b", "a"], "  note", True, 30)
    d = papers.update_paper(pid, PaperPatch(rating=0, est_minutes=None))
    assert d.rating is None and d.est_minutes is None
    d = papers.update_paper(pid, PaperPatch(notes=""))
    assert not d.has_notes
    kinds = [e.kind for e in d.events]
    assert kinds.count("rating") == 2 and "priority" in kinds and "tags" in kinds and kinds.count("notes") == 2
    with pytest.raises(LookupError):
        papers.update_paper("missing", PaperPatch(priority=1))


def test_bulk_update(metas, guard):
    ids = [add(metas, aid)[0] for aid in metas]
    papers.update_paper(ids[0], PaperPatch(tags=["keep", "drop"]))
    n = papers.bulk_update(BulkPatch(ids=[*ids, "missing", ids[0]], patch=PaperPatch(status="reading", priority=1),
                                     add_tags=["New"], remove_tags=["drop"]))
    assert n == 3
    assert papers.get_paper(ids[0])["tags"] == ["keep", "new"]
    assert all(papers.get_paper(i)["status"] == "reading" for i in ids)
    assert len([o for o in outbox() if o["status"] == "pending"]) == 3
    assert guard == [1]          # one submission for the whole batch


def test_summaries_detail_folders_qa_mentions(metas):
    pid, _ = add(metas)
    other, _ = add(metas, "2612.08461")
    c = db.conn()
    now = db.now_iso()
    c.execute("INSERT INTO folders(folder_id, name, type, synced_at) VALUES ('f1','Policy optimisation','custom',?)", (now,))
    c.execute("INSERT INTO folders(folder_id, name, type, synced_at) VALUES ('f0','Want to read','default-to-read',?)", (now,))
    c.execute("INSERT INTO paper_folders VALUES (?, 'f1'), (?, 'f0'), (?, 'f1')", (pid, pid, other))
    c.execute("INSERT INTO paper_qa(paper_id, question, answer_md, status, created_at) VALUES (?, 'q1', 'a1', 'ready', '2026-01-01T00:00:00Z')", (pid,))
    c.execute("INSERT INTO paper_qa(paper_id, question, status, created_at) VALUES (?, 'q2', 'running', '2026-01-02T00:00:00Z')", (pid,))
    for date in ("2026-12-01", "2026-12-07"):
        bid = c.execute("INSERT INTO briefs(date, status, created_at) VALUES (?, 'ready', ?)", (date, now)).lastrowid
        c.execute("INSERT INTO brief_items(brief_id, paper_id, section, rank, reason) VALUES (?, ?, 'focus', 1, ?)",
                  (bid, pid, f"why {date}"))
    s = papers.get_summaries([pid, "missing", other])
    assert set(s) == {pid, other}
    assert sorted(f.folder_id for f in s[pid].folders) == ["f0", "f1"]
    d = papers.get_detail(pid)
    assert [q.question for q in d.qa] == ["q2", "q1"]
    assert [m.brief_date for m in d.brief_mentions] == ["2026-12-07", "2026-12-01"]
    assert papers.get_detail("missing") is None
    folders = papers.list_folders()
    assert [(f.folder_id, f.paper_count) for f in folders] == [("f0", 1), ("f1", 2)]


def test_library_ids_tags_delete(metas):
    a, _ = add(metas, tags=["rl"])
    b, _ = add(metas, "2612.08461", status="inbox", tags=["rl", "x"])
    c_, _ = add(metas, "2611.30325", status="archived", tags=["rl", "distill"])
    assert papers.library_ids() == {a, c_}
    assert papers.library_ids(("inbox",)) == {b}
    assert [(t.tag, t.count) for t in papers.list_tags()] == [("rl", 2), ("distill", 1)]
    assert papers.resolve_paper_id("arXiv:2501.12948v3") == a
    assert papers.delete_paper(a) and not papers.delete_paper(a)
    assert papers.get_paper(a) is None


@pytest.mark.parametrize("origin", ["alphaxiv_sync", "zotero_sync", "import"])
def test_bulk_origins_do_not_invent_reading_dates(metas, origin):
    """A library sync or import says a paper is done/reading there, not that it was finished today."""
    done, _ = papers.upsert_paper({"arxiv_id": "2501.12948", "title": "x"}, origin=origin, status="done")
    reading, _ = papers.upsert_paper({"arxiv_id": "2401.00001", "title": "y"}, origin=origin, status="reading")
    assert papers.get_paper(done)["finished_at"] is None and papers.get_paper(done)["status"] == "done"
    assert papers.get_paper(reading)["started_at"] is None and papers.get_paper(reading)["status"] == "reading"
    # an inbox paper promoted by the same kind of source is not stamped either
    inbox, _ = papers.upsert_paper({"arxiv_id": "2401.00002", "title": "z"}, origin="brief", status="inbox")
    papers.upsert_paper({"arxiv_id": inbox}, origin=origin, status="done")
    p = papers.get_paper(inbox)
    assert p["status"] == "done" and p["finished_at"] is None
    # nothing of it counts as recently finished
    recent = db.conn().execute(
        "SELECT count(*) FROM papers WHERE status = 'done' AND finished_at >= '2000-01-01'"
    ).fetchone()[0]
    assert recent == 0
    # a later change made in the app does stamp
    papers.set_status(done, "reading")
    papers.set_status(done, "done")
    assert papers.get_paper(done)["finished_at"] and papers.get_paper(done)["started_at"]


def test_user_additions_and_changes_keep_reading_dates(metas):
    pid, _ = papers.upsert_paper({"arxiv_id": "2501.12948", "title": "x"}, origin="ui", status="done")
    assert papers.get_paper(pid)["finished_at"]
    inbox, _ = papers.upsert_paper({"arxiv_id": "2401.00002", "title": "z"}, origin="brief", status="inbox")
    papers.upsert_paper({"arxiv_id": inbox}, origin="ui", status="reading")
    assert papers.get_paper(inbox)["started_at"]
    other, _ = papers.upsert_paper({"arxiv_id": "2401.00001", "title": "y"}, origin="ui", status="to_read")
    papers.set_status(other, "done", origin="alphaxiv_sync", reading_dates=False)
    p = papers.get_paper(other)
    assert p["status"] == "done" and p["finished_at"] is None and p["status_changed_at"]
