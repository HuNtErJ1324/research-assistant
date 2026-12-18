"""routes/alphaxiv.py: overview, ask, discover, feed, save (HTTP level, fake claude + fake arXiv)."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from synthetic_library import WTR
from test_alphaxiv_support import Bridge

from research_assist import alphaxiv, arxiv, db, jobs, papers, sync  # noqa: F401 - sync registers the outbox job
from research_assist.claude_cli import ALPHAXIV_PREFIX, ClaudeBusy, ClaudeRun, ToolCall
from research_assist.routes import alphaxiv as r_alphaxiv
from research_assist.routes import papers as r_papers


@pytest.fixture
def api(monkeypatch):
    """The alphaXiv router mounted before the generic papers router, as in app.py."""
    monkeypatch.setattr(jobs.JobContext, "chain", lambda self, kind, args=None: None)
    monkeypatch.setattr(r_alphaxiv, "_submit_embed", lambda pid: None)
    app = FastAPI()
    app.include_router(r_alphaxiv.router)
    app.include_router(r_papers.router)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def metas(monkeypatch):
    calls: list[list[str]] = []

    def fetch(ids):
        calls.append(list(ids))
        return {i: arxiv.ArxivMeta(arxiv_id=i, title=f"Title {i}", authors=["A. Author"], abstract=f"Abstract {i}",
                                   published_date="2026-12-01", updated_date="2026-12-01", categories=["cs.LG"])
                for i in ids if not i.endswith("99999")}

    monkeypatch.setattr(arxiv, "fetch_metadata", fetch)
    return calls


def add(pid: str, status: str = "to_read") -> None:
    papers.upsert_paper({"arxiv_id": pid, "title": f"Paper {pid}"}, origin="ui", status=status)


def test_overview_routes(api, fake_claude, fixture_text, monkeypatch):
    monkeypatch.setattr(papers, "submit_outbox", lambda: None)
    bridge = Bridge(fake_claude, get_paper_content=fixture_text("get_paper_content.md"))
    assert api.get("/api/papers/2501.12948/overview").status_code == 404
    add("2501.12948")
    r = api.get("/api/papers/2501.12948v2/overview")       # any arXiv form resolves
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["paper_id"] == "2501.12948" and body["markdown"].startswith("## Research Report") and body["fetched_at"]
    assert api.get("/api/papers/2501.12948").json()["overview"] == body["markdown"]
    api.get("/api/papers/2501.12948/overview")
    assert len(bridge.sessions) == 1
    bridge.on("get_paper_content", lambda a: ("No paper found for this URL", True))
    r = api.get("/api/papers/2501.12948/overview", params={"refresh": "true"})
    assert r.status_code == 404 and "no report" in r.json()["detail"]
    # old-style ids contain a slash
    add("hep-th/9901001")
    bridge.on("get_paper_content", "## Research Report: old paper\n" + "text " * 100)
    r = api.get("/api/papers/hep-th%2F9901001/overview")
    assert r.status_code == 200 and bridge.calls_of()[-1][1] == {"url": "https://arxiv.org/abs/hep-th/9901001"}


def test_overview_connector_unavailable_is_503(api, fake_claude):
    add("2501.12948")
    fake_claude.queue(ClaudeRun(ok=False, mcp_status={"claude.ai Alphaxiv": "needs-auth"}))
    r = api.get("/api/papers/2501.12948/overview")
    assert r.status_code == 503 and "alphaXiv connector unavailable" in r.json()["detail"]


def test_busy_claude_is_503_with_retry_after(api, fake_claude):
    """Every claude slot is taken by background runs: the synchronous routes answer at once, not hang."""
    add("2501.12948")
    fake_claude.handler = lambda prompt, **kw: (_ for _ in ()).throw(
        ClaudeBusy("claude is busy: 2 runs are already in progress; try again in a minute"))
    for r in (api.get("/api/papers/2501.12948/overview"),
              api.post("/api/discover", json={"question": "scaling laws"}),
              api.get("/api/discover/feed", params={"kind": "for_you"})):
        assert r.status_code == 503 and "claude is busy" in r.json()["detail"], r.text
        assert r.headers["Retry-After"] == "30"
    assert [c["slot_wait_s"] for c in fake_claude.calls] == [alphaxiv.INTERACTIVE_SLOT_WAIT_S] * 3
    assert papers.get_paper("2501.12948")["overview"] is None


def test_ask_route(api, fake_claude):
    add("2501.12948")
    fake_claude.queue(ClaudeRun(
        ok=True, structured={"answer_md": "GRPO with rule-based rewards (§2.2)."},
        tool_calls=[ToolCall(id="a", name=ALPHAXIV_PREFIX + "answer_pdf_queries",
                             input={"paper": "2501.12948", "queries": ["reward"]}, result_text="<paper/>")],
        mcp_status={"claude.ai Alphaxiv": "connected"}))
    r = api.post("/api/papers/2501.12948/ask", json={"question": "Which RL algorithm?"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["question"] == "Which RL algorithm?" and body["job_id"]
    # jobs run inline in tests, so the answer is already there
    detail = api.get("/api/papers/2501.12948").json()
    assert detail["qa"][0]["status"] == "ready" and detail["qa"][0]["answer_md"].startswith("GRPO")
    assert jobs.get_job(body["job_id"])["result"]["id"] == body["id"]
    assert api.post("/api/papers/2501.99999/ask", json={"question": "Why?"}).status_code == 404
    assert api.post("/api/papers/2501.12948/ask", json={"question": "?"}).status_code == 422


def test_discover_route(api, fake_claude, fixture_text):
    bridge = Bridge(fake_claude, discover_papers=fixture_text("discover_papers.txt"))
    add("2611.30325", status="reading")
    r = api.post("/api/discover", json={"question": "on-policy distillation", "prioritize": "recency"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cached"] is False and len(body["results"]) == 39
    hit = next(x for x in body["results"] if x["paper_id"] == "2611.30325")
    assert hit["in_library"] is True and hit["status"] == "reading"
    assert bridge.calls_of("discover_papers")[0][1]["prioritize"] == "recency"
    again = api.post("/api/discover", json={"question": "on-policy distillation", "prioritize": "recency"}).json()
    assert again["cached"] is True and len(bridge.sessions) == 1
    assert api.post("/api/discover", json={"question": "x"}).status_code == 422


def test_discover_route_unavailable(api, fake_claude):
    fake_claude.queue(ClaudeRun(ok=False, error="claude run ended with error_during_execution: Please run /login"))
    r = api.post("/api/discover", json={"question": "scaling laws"})
    assert r.status_code == 503 and "Please run /login" in r.json()["detail"]


def test_feed_route(api, fake_claude, metas):
    bridge = Bridge(fake_claude, get_hot_feed=json.dumps(
        {"papers": [{"universal_paper_id": "2612.00001"}, {"universal_paper_id": "some-link-blog"},
                    {"universal_paper_id": "2612.00002"}]}))
    r = api.get("/api/discover/feed", params={"kind": "hot", "limit": 10})
    assert r.status_code == 200, r.text
    body = r.json()
    assert [x["paper_id"] for x in body["results"]] == ["2612.00001", "2612.00002"]
    assert body["results"][0]["snippet"] == "Abstract 2612.00001" and body["cached"] is False
    assert bridge.calls_of() == [("get_hot_feed", {"limit": alphaxiv.FEED_FETCH_LIMIT})]
    assert api.get("/api/discover/feed", params={"kind": "hot", "limit": 10}).json()["cached"] is True
    # Any other limit is a slice of the same cached fetch: no new claude session.
    one = api.get("/api/discover/feed", params={"kind": "hot", "limit": 1}).json()
    assert one["cached"] is True and [x["paper_id"] for x in one["results"]] == ["2612.00001"]
    assert len(bridge.sessions) == 1
    assert api.get("/api/discover/feed", params={"kind": "cold"}).status_code == 422
    assert api.get("/api/discover/feed", params={"limit": 500}).status_code == 422


def test_feed_route_arxiv_down(api, fake_claude, monkeypatch):
    Bridge(fake_claude, get_for_you_feed='{"papers":[{"universal_paper_id":"2612.00001"}]}')

    def down(ids):
        raise arxiv.ArxivError("arXiv API unavailable after 3 attempts: HTTP 503")

    monkeypatch.setattr(arxiv, "fetch_metadata", down)
    r = api.get("/api/discover/feed", params={"kind": "for_you"})
    assert r.status_code == 502 and "arXiv" in r.json()["detail"]


def test_save_new_paper_pushes_to_alphaxiv(api, fake_claude, metas):
    """Save → upsert (source discover) → outbox push (inline): sync first (folders unknown), then save
    (and ask alphaXiv which folders hold the paper, in case it must leave Reading/Completed)."""
    bridge = Bridge(fake_claude, save_papers_to_folder="Saved 1 paper.", remove_papers_from_folder="Removed.")
    r = api.post("/api/discover/save", json={"arxiv_id": "arXiv:2612.08461v1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == "2612.08461" and body["source"] == "discover" and body["status"] == "to_read"
    assert body["title"] == "Title 2612.08461" and body["abstract"] == "Abstract 2612.08461"
    assert bridge.calls_of() == [
        ("list_library", {"include_papers": True}),
        ("save_papers_to_folder", {"paper_ids_or_urls": ["2612.08461"], "folder_id": WTR}),
        ("list_library", {"paper_ids_or_urls": ["2612.08461"]}),
    ]
    assert len(bridge.sessions) == 2      # the sync, then one push session (nothing to remove)
    row = papers.get_paper("2612.08461")
    assert row["in_alphaxiv"] == 1 and row["remote_status"] == "to_read"
    ops = db.conn().execute("SELECT status FROM alphaxiv_outbox").fetchall()
    assert [o["status"] for o in ops] == ["done"]


def test_save_variants(api, fake_claude, metas, monkeypatch):
    pushed: list[int] = []
    monkeypatch.setattr(papers, "submit_outbox", lambda: pushed.append(1))
    # no push requested
    r = api.post("/api/discover/save", json={"arxiv_id": "2612.00010", "status": "reading", "push_to_alphaxiv": False})
    assert r.status_code == 200 and r.json()["status"] == "reading" and pushed == []
    # existing inbox paper is promoted and pushed
    papers.upsert_paper({"arxiv_id": "2612.00011", "title": "Suggested", "source": "brief"}, origin="brief", status="inbox")
    r = api.post("/api/discover/save", json={"arxiv_id": "2612.00011"})
    assert r.json()["status"] == "to_read" and r.json()["source"] == "brief" and pushed == [1]
    # existing library paper is left alone
    add("2612.00012", status="done")
    n_fetch = len(metas)
    r = api.post("/api/discover/save", json={"arxiv_id": "2612.00012"})
    assert r.json()["status"] == "done" and pushed == [1] and len(metas) == n_fetch
    # two-way sync off → nothing queued
    db.update_settings({"alphaxiv_two_way_sync": False})
    api.post("/api/discover/save", json={"arxiv_id": "2612.00013"})
    assert pushed == [1]
    # errors
    assert api.post("/api/discover/save", json={"arxiv_id": "not an id"}).status_code == 422
    r = api.post("/api/discover/save", json={"arxiv_id": "2612.99999"})
    assert r.status_code == 404 and "arXiv has no paper" in r.json()["detail"]
    pending = db.conn().execute("SELECT paper_id FROM alphaxiv_outbox WHERE status='pending'").fetchall()
    assert [p["paper_id"] for p in pending] == ["2612.00011"]
