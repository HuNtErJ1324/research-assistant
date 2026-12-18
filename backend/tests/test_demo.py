"""The sample library (demo.py): what it loads, that it never reaches alphaXiv or the network, loading it on
the first start of an empty database, following a timezone chosen after loading, and removing it (keeping
papers the user has elsewhere)."""

from __future__ import annotations

import pytest

from datetime import timedelta

from research_assist import (
    bibtex, brief, config, db, demo, fulltext, library_jobs, papers, projects, search,
)
from research_assist.__main__ import main
from research_assist.models import ProjectCreate


@pytest.fixture
def seeded(app_env):
    counts = demo.seed()
    return counts


@pytest.fixture
def no_outbox_job(monkeypatch):
    """Status changes may queue alphaXiv ops; don't run the outbox job (it would ask claude)."""
    monkeypatch.setattr(papers, "submit_outbox", lambda: None)


def _count(sql: str, *params) -> int:
    return db.conn().execute(sql, params).fetchone()[0]


def _pending_ops(paper_id: str) -> int:
    return _count("SELECT count(*) FROM alphaxiv_outbox WHERE paper_id = ? AND status = 'pending'", paper_id)


# ------------------------------------------------------------------------------------------------
# The packaged data
# ------------------------------------------------------------------------------------------------
def test_sample_data_is_consistent():
    meta = demo._arxiv()
    sample = demo._sample()
    assert len(meta) >= 25
    for aid, m in meta.items():
        assert m["title"] and m["abstract"] and m["authors"] and m["published_date"], aid
        assert m["bibtex"] and m["bibtex"].startswith("@"), aid
    referenced = set(sample["papers"])
    for b in sample["briefs"]:
        referenced |= {it["paper"] for it in b["items"]}
    for p in sample["projects"]:
        referenced |= {pp["id"] for pp in p["papers"]}
    for n in sample["notes"]:
        referenced |= set(n["papers"])
    assert referenced <= set(meta), referenced - set(meta)
    for h in sample["highlights"]:           # highlights quote the paper's real abstract
        assert h["text"] in meta[h["paper"]]["abstract"], h["text"][:60]
    assert len(sample["interests"]) == 5 and sum(i["source"] == "suggested" for i in sample["interests"]) == 1


# ------------------------------------------------------------------------------------------------
# Seeding
# ------------------------------------------------------------------------------------------------
def test_seed_loads_a_complete_library_without_jobs_or_network(seeded):
    assert seeded == {"papers": 31, "projects": 2, "documents": 3, "interests": 5, "briefs": 3, "repos": 2}
    assert _count("SELECT count(*) FROM papers WHERE status != 'inbox'") >= 24
    assert _count("SELECT count(*) FROM papers WHERE status = 'reading'") >= 3
    assert _count("SELECT count(*) FROM papers WHERE rating IS NOT NULL") >= 10
    assert _count("SELECT count(*) FROM paper_annotations") == 7
    assert _count("SELECT count(*) FROM jobs") == 0
    assert _count("SELECT count(*) FROM alphaxiv_outbox") == 0
    # Fields that keep enrichment and BibTeX resolution away from the network.
    assert _count("SELECT count(*) FROM papers WHERE metadata_fetched_at IS NULL OR abstract = ''") == 0
    assert _count("SELECT count(*) FROM papers WHERE bibtex_source != 'arxiv' OR cite_key IS NULL") == 0
    assert library_jobs._candidates(None) == []
    assert bibtex.fill_candidates() == []
    # Highlights are searchable like synced ones.
    lora = papers.get_paper("2106.09685")
    assert "10,000 times" in lora["annotations"]


def test_seed_dates_are_relative_to_today(seeded):
    from research_assist import brief

    today = db.today_local()
    b = brief.get_brief(today.isoformat())
    assert b is not None and b.status == "ready" and b.kind == "ai" and b.model == demo.SAMPLE_MODEL
    assert [i.section for i in b.items] == ["focus", "skim", "skim", "new", "new", "new", "new"]
    assert b.items[0].paper.id == "2210.02747"
    dates = [s.date for s in brief.list_briefs()]
    assert dates[0] == today.isoformat() and len(dates) == 3
    older = brief.get_brief(dates[2])
    assert {i.feedback for i in older.items} >= {"up", "saved", "dismissed"}
    # Feedback took effect like a click would: saved → backlog, dismissed → archived.
    assert papers.get_paper("2612.18472")["status"] == "to_read"
    assert papers.get_paper("2612.23699")["status"] == "archived"
    assert papers.get_paper("2612.28260")["status"] == "inbox"
    assert db.conn().execute("SELECT markdown FROM briefs WHERE date = ?", (today.isoformat(),)).fetchone()[0]
    reading = papers.get_paper("2210.02747")
    started = db.parse_iso(reading["started_at"]).astimezone(db.tz()).date()
    assert (today - started).days == 3


def test_seed_refuses_twice_and_leaves_existing_rows_alone(app_env):
    papers.upsert_paper({"arxiv_id": "2106.09685", "title": "My own LoRA row", "source": "manual"}, origin="ui")
    demo.seed()
    assert papers.get_paper("2106.09685")["title"] == "My own LoRA row"
    assert "2106.09685" not in demo.paper_ids()
    with pytest.raises(demo.DemoError):
        demo.seed()


def test_projects_export_bibtex_without_network(seeded, monkeypatch):
    submitted = []
    monkeypatch.setattr(bibtex, "submit_fill", lambda ids=None, **k: submitted.append(ids))
    proj = next(p for p in projects.list_projects() if p.name == "Lab Paper Search")
    name, text = projects.export_bibtex(proj.id)
    assert name == "lab-paper-search.bib"
    assert text.count("\n@") + text.startswith("@") - 1 == 7      # 7 entries after the @comment header
    assert "@misc{khattab2020colbert," in text.replace(" ", "")
    assert submitted == []                                          # nothing needed resolving
    _, cites = projects.export_bibtex(proj.id, "cite")
    assert "lewis2020retrieval" not in cites                        # RAG is only "related"


def test_keyword_search_finds_sample_papers_and_highlights(seeded):
    res = search.search_papers("late interaction", mode="keyword")
    assert "2004.12832" in [r.id for r in res.items]
    res = search.search_papers("score matching", mode="keyword")   # a highlight's comment / abstract
    assert "2006.11239" in [r.id for r in res.items]


# ------------------------------------------------------------------------------------------------
# Following the timezone
# ------------------------------------------------------------------------------------------------
FAR_WEST, FAR_EAST = "Pacific/Pago_Pago", "Pacific/Kiritimati"   # UTC-11 and UTC+14: never the same date


def _local(ts: str):
    return db.parse_iso(ts).astimezone(db.tz())


@pytest.mark.parametrize(("first", "then"), [(FAR_WEST, FAR_EAST), (FAR_EAST, FAR_WEST)])
def test_a_zone_chosen_after_loading_moves_the_sample(app_env, no_outbox_job, first, then):
    """Docker loads the sample before the browser's zone is known; the zone the web app then adopts must not
    turn today's sample brief into yesterday's (or tomorrow's)."""
    db.update_settings({"timezone": first})
    demo.seed()
    papers.set_status("2011.13456", "reading")              # the user's own change, after loading
    mine = db.conn().execute("SELECT at FROM paper_events WHERE paper_id = '2011.13456' ORDER BY id DESC "
                             "LIMIT 1").fetchone()["at"]
    dates_before = [b.date for b in brief.list_briefs()]

    db.update_settings({"timezone": then})
    assert demo.follow_timezone()
    today = db.today_local()
    flagship = brief.get_brief(today.isoformat())
    assert flagship is not None and flagship.items[0].paper.id == "2210.02747"
    dates = [b.date for b in brief.list_briefs()]
    assert dates[0] == today.isoformat() and len(dates) == len(dates_before) == 3
    assert [db.parse_iso(f"{a}T00:00:00Z") - db.parse_iso(f"{b}T00:00:00Z") for a, b in zip(dates, dates[1:])] \
        == [db.parse_iso(f"{a}T00:00:00Z") - db.parse_iso(f"{b}T00:00:00Z") for a, b in zip(dates_before,
                                                                                         dates_before[1:])]
    started = _local(papers.get_paper("2210.02747")["started_at"])      # 3 days ago at 20:30, local time
    assert (today - started.date()).days == 3 and (started.hour, started.minute) == (20, 30)
    seeded = db.parse_iso(demo.state()["seeded_at"])
    newest = db.conn().execute("SELECT max(at) FROM paper_events WHERE origin != 'ui' OR at < ?",
                               (demo.state()["seeded_at"],)).fetchone()[0]
    assert db.parse_iso(newest) <= seeded - timedelta(minutes=5)     # still nothing after the moment of loading
    assert db.conn().execute("SELECT count(*) FROM paper_events WHERE at = ?", (mine,)).fetchone()[0] >= 1
    assert db.conn().execute("SELECT markdown FROM briefs WHERE date = ?", (today.isoformat(),)).fetchone()[0]
    assert demo.state()["zone"] == then and not demo.follow_timezone()   # once


def test_the_settings_route_moves_the_sample_with_the_zone(monkeypatch, app_env):
    from fastapi.testclient import TestClient

    from research_assist.app import create_app

    monkeypatch.setenv("RA_DEMO", "1")
    monkeypatch.setenv("RA_TIMEZONE", FAR_WEST)
    config.reset_config()
    with TestClient(create_app()) as client:
        assert client.get("/api/status").json()["demo"]["papers"] == 31
        assert client.put("/api/settings", json={"timezone": FAR_EAST}).status_code == 200
        today = client.get("/api/status").json()["now"][:10]
        b = client.get("/api/briefs/today").json()
        assert b["date"] == today and b["items"][0]["paper"]["id"] == "2210.02747"


def test_restart_with_another_zone_moves_it_too(monkeypatch, app_env):
    from fastapi.testclient import TestClient

    from research_assist.app import create_app

    monkeypatch.setenv("RA_DEMO", "1")
    monkeypatch.setenv("RA_TIMEZONE", FAR_EAST)
    config.reset_config()
    with TestClient(create_app()):
        pass
    monkeypatch.setenv("RA_TIMEZONE", FAR_WEST)                   # e.g. set in docker.env since
    config.reset_config()
    with TestClient(create_app()) as client:
        assert client.get("/api/briefs/today").json()["items"][0]["paper"]["id"] == "2210.02747"
    assert demo.state()["zone"] == FAR_WEST


# ------------------------------------------------------------------------------------------------
# Never alphaXiv, never the nightly downloads
# ------------------------------------------------------------------------------------------------
def test_sample_papers_never_reach_the_alphaxiv_outbox(seeded, no_outbox_job):
    assert db.get_settings().alphaxiv_two_way_sync
    papers.set_status("2011.13456", "reading")
    assert papers.get_paper("2011.13456")["status"] == "reading"
    assert not papers.push_status_if_enabled("2011.13456")
    assert not papers.enqueue_alphaxiv("2011.13456", "add_to_folder", {"folder_id": "f1"})
    assert _count("SELECT count(*) FROM alphaxiv_outbox") == 0
    # The user's own papers still sync.
    papers.upsert_paper({"arxiv_id": "2401.00001", "title": "Mine", "source": "manual"}, origin="ui")
    papers.set_status("2401.00001", "reading")
    assert _pending_ops("2401.00001") == 1


def test_fulltext_sweep_skips_sample_papers(seeded):
    assert not set(fulltext._candidates([], force=False)) & demo.paper_ids()
    assert fulltext._candidates(["2106.09685"], force=True)[:1] == ["2106.09685"]   # asked for: fetched


def test_fulltext_sample_papers_fetched_when_asked(seeded, monkeypatch):
    """The scheduled sweep says why it fetched nothing; Fetch missing full texts (a run started by hand,
    POST /api/jobs/fulltext) fetches the sample's PDFs too."""
    from research_assist import jobs
    from research_assist.routes import system

    fetched: list[str] = []
    monkeypatch.setattr(fulltext, "_pdftotext", lambda: "/usr/bin/pdftotext")
    monkeypatch.setattr(fulltext, "_fetch", lambda paper, run: fetched.append(paper["id"]))   # None: deferred
    monkeypatch.setattr(fulltext.passages, "submit_embed", lambda: None)
    st = fulltext.status()
    assert st.sample_due == st.pending == st.eligible > 0             # every sample library paper waits
    swept = jobs.get_job(jobs.submit("fulltext", trigger="schedule"))
    assert swept["result"]["candidates"] == 0 and swept["result"]["sample_waiting"] == st.sample_due
    assert "sample papers are fetched only when you ask" in swept["progress"] and fetched == []
    asked = system.trigger_job("fulltext")
    assert jobs.get_job(asked.id)["args"] == {"include_sample": True}
    assert len(fetched) == st.sample_due and set(fetched) <= demo.paper_ids()


def test_alphaxiv_sync_releases_papers_the_user_has_there(seeded, no_outbox_job):
    before = papers.get_paper("2106.09685")
    assert before["notes"] and before["rating"] == 5
    assert demo.release(["2106.09685", "2401.99999"]) == ["2106.09685"]
    after = papers.get_paper("2106.09685")
    assert after["notes"] == "" and after["rating"] is None and after["tags"] == []
    assert after["annotations"] == ""
    assert "2106.09685" not in demo.paper_ids()
    papers.set_status("2106.09685", "archived")
    assert _pending_ops("2106.09685") == 1                          # theirs now: pushed like any other


# ------------------------------------------------------------------------------------------------
# Removing it
# ------------------------------------------------------------------------------------------------
def test_clear_removes_the_sample_and_keeps_what_the_user_has_elsewhere(seeded):
    c = db.conn()
    c.execute("UPDATE papers SET in_alphaxiv = 1 WHERE id = '2103.00020'")          # on alphaXiv too
    c.execute("INSERT INTO zotero_items(item_key, paper_id, version, synced_at) "
              "VALUES ('Z1', '2205.14135', 1, '2026-01-01T00:00:00Z')")              # in Zotero too
    mine = projects.create_project(ProjectCreate(name="My project"))
    projects.add_papers(mine.id, ["2104.08663"])                                     # in my own project
    c.execute("UPDATE papers SET rating = 2 WHERE id = '2103.00020'")                # changed by the user
    papers.upsert_paper({"arxiv_id": "2401.00001", "title": "Mine", "source": "manual"}, origin="ui")

    result = demo.clear()
    assert result["kept"] == 3 and result["papers"] == 28
    assert result["projects"] == 2 and result["briefs"] == 3 and result["documents"] == 3
    assert result["interests"] == 5
    left = {r[0] for r in c.execute("SELECT id FROM papers")}
    assert left == {"2103.00020", "2205.14135", "2104.08663", "2401.00001"}
    clip = papers.get_paper("2103.00020")
    assert clip["notes"] == "" and clip["tags"] == [] and clip["rating"] == 2       # the user's rating stays
    for table in ("briefs", "interests", "github_projects", "documents", "paper_annotations"):
        assert _count(f"SELECT count(*) FROM {table}") == 0, table
    assert [p.name for p in projects.list_projects()] == ["My project"]
    assert demo.summary() is None and demo.paper_ids() == set()
    # Cleared for good: an empty database is not filled again, but loading it by hand still works.
    assert not demo.database_empty()
    assert demo.clear()["papers"] == 0


def test_clear_keeps_notes_the_user_edited(seeded):
    doc_id = demo.state()["documents"][0]
    db.conn().execute("UPDATE documents SET body = body || 'more', updated_at = '2099-01-01T00:00:00Z' "
                      "WHERE id = ?", (doc_id,))
    assert demo.clear()["documents"] == 2
    assert _count("SELECT count(*) FROM documents") == 1


# ------------------------------------------------------------------------------------------------
# First start, API and CLI
# ------------------------------------------------------------------------------------------------
def _with_demo(monkeypatch, value: str) -> None:
    monkeypatch.setenv("RA_DEMO", value)
    config.reset_config()


def test_first_start_of_an_empty_database_loads_it(monkeypatch, app_env):
    from fastapi.testclient import TestClient

    from research_assist.app import create_app

    _with_demo(monkeypatch, "1")
    with TestClient(create_app()) as client:
        status = client.get("/api/status").json()
        assert status["demo"]["papers"] == 31
        assert status["library_count"] >= 24
        r = client.post("/api/demo/clear")
        assert r.status_code == 200 and r.json()["papers"] == 31
        assert client.get("/api/status").json()["demo"] is None
    with TestClient(create_app()) as client:                       # a restart doesn't bring it back
        assert client.get("/api/status").json()["demo"] is None
        assert client.get("/api/papers").json()["total"] == 0


def test_not_loaded_when_turned_off_or_the_database_has_data(monkeypatch, app_env):
    _with_demo(monkeypatch, "0")
    assert not demo.autoseed()
    _with_demo(monkeypatch, "1")
    projects.create_project(ProjectCreate(name="Existing"))
    assert not demo.autoseed()
    assert demo.summary() is None


def test_load_it_again_from_the_web_app(client, monkeypatch):
    from research_assist import jobs

    started: list[str] = []
    monkeypatch.setattr(jobs, "submit", lambda kind, *a, **k: started.append(kind) or len(started))
    r = client.post("/api/demo/seed")
    assert r.status_code == 200 and r.json()["papers"] == 31
    assert started == ["embed", "passages_embed"]                  # semantic search finds it right away
    assert client.post("/api/demo/seed").status_code == 409
    assert client.post("/api/demo/clear").json()["papers"] == 31
    assert client.post("/api/demo/seed").json()["briefs"] == 3


def test_cli_seed_and_clear(app_env, capsys):
    from research_assist import embeddings

    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed)
    try:
        assert main(["demo", "seed"]) == 0
    finally:
        embeddings.reset_backend()
    out = capsys.readouterr().out
    assert "31 papers" in out and "indexed it for semantic search (31 papers, " in out
    assert _count("SELECT count(*) FROM embeddings") == 31
    assert _count("SELECT count(*) FROM chunks WHERE vector IS NULL") == 0
    assert main(["demo", "seed"]) == 1
    assert main(["demo", "clear"]) == 0
    assert "31 papers" in capsys.readouterr().out
    assert _count("SELECT count(*) FROM papers") == 0
    assert main(["demo", "seed"]) == 0                             # no model here: keyword search still works
    assert "not indexed for semantic search yet" in capsys.readouterr().out


def test_alphaxiv_notes_sync_leaves_sample_highlights_alone(seeded, monkeypatch):
    from research_assist import alphaxiv, jobs
    from research_assist.app import _register_job_modules

    _register_job_modules()
    monkeypatch.setattr(alphaxiv, "call_tool", lambda name, args, **kw: "")    # nothing annotated on alphaXiv
    job = jobs.get_job(jobs.submit("alphaxiv_notes_sync", trigger="manual"))
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["removed"] == 0
    assert _count("SELECT count(*) FROM paper_annotations") == 7
