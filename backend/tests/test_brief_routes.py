"""routes/briefs.py: Briefs endpoints and the Atom feed (parsed with xml.etree)."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from research_assist import brief, claude_cli, config, db, papers
from research_assist.claude_cli import ClaudeError, ClaudeRun, ToolCall

A = "{http://www.w3.org/2005/Atom}"
DATE = "2026-12-08"
GRPO = "2501.00001"
OPD = "2501.00002"


@pytest.fixture(autouse=True)
def setup(monkeypatch, fake_claude):
    from research_assist import github, interests

    monkeypatch.setattr(papers, "submit_outbox", lambda: None)
    monkeypatch.setattr(interests, "list_interests", lambda active_only=False: [], raising=False)
    monkeypatch.setattr(interests, "ensure_seeded", lambda: 0, raising=False)
    monkeypatch.setattr(github, "is_connected", lambda: False, raising=False)
    for pid, title in ((GRPO, "GRPO with <Variance> Reduction & Friends"), (OPD, "On-Policy Distillation")):
        papers.upsert_paper({"arxiv_id": pid, "title": title, "abstract": "policy optimization", "source": "alphaxiv"},
                            origin="alphaxiv_sync", status="to_read")

    def handler(prompt, **kw):
        search = ToolCall(id="s0", name=claude_cli.alphaxiv_tool("discover_papers"), input={}, result_text="")
        return ClaudeRun(ok=True, subtype="success", cost_usd=0.1, tool_calls=[search], structured={
            "headline": "Today: <script>alert(1)</script> & variance",
            "intro_md": "Read **this** <b>first</b>.",
            "focus": {"paper_id": GRPO, "title": "GRPO with <Variance> Reduction & Friends",
                      "reason": "Builds on [your repo](https://example.com).", "takeaways": ["K = 8 rollouts"],
                      "est_minutes": 40, "connects_to": ["RL"]},
            "skim": [{"paper_id": OPD, "title": "On-Policy Distillation", "reason": "Short.", "takeaways": [],
                      "est_minutes": 10, "connects_to": []}],
            "new": [], "nudges": ["Finish *X*."],
        })

    fake_claude.handler = handler
    return fake_claude


def generate(client, date: str = DATE, force: bool = False):
    r = client.post("/api/briefs/generate", json={"date": date, "force": force})
    assert r.status_code == 202, r.text
    return r.json()


def test_today_404_then_generate_and_fetch(client):
    r = client.get("/api/briefs/today")
    assert r.status_code == 404 and "no brief for today" in r.json()["detail"]
    today = db.today_local().isoformat()
    job = client.post("/api/briefs/generate", json={}).json()
    assert job["kind"] == "brief" and job["args"] == {"date": today}
    assert client.get(f"/api/jobs/{job['id']}").json()["status"] == "succeeded"
    b = client.get("/api/briefs/today").json()
    assert b["date"] == today and b["status"] == "ready" and b["kind"] == "ai"
    assert [i["section"] for i in b["items"]] == ["focus", "skim"]
    assert b["items"][0]["paper"]["id"] == GRPO and b["items"][0]["takeaways"] == ["K = 8 rollouts"]


def test_get_list_and_errors(client):
    job = generate(client)
    assert job["args"] == {"date": DATE}
    b = client.get(f"/api/briefs/{DATE}").json()
    assert b["status"] == "ready" and b["job_id"] == job["id"] and b["cost_usd"] == 0.1
    assert client.get("/api/briefs/2020-01-01").status_code == 404
    assert client.get("/api/briefs/yesterday").status_code == 422
    assert client.post("/api/briefs/generate", json={"date": "2026-13-45"}).status_code == 422
    assert client.post("/api/briefs/generate", json={"date": "Dec 8"}).status_code == 422
    listing = client.get("/api/briefs?limit=5").json()
    assert listing == [{"id": b["id"], "date": DATE, "status": "ready", "kind": "ai", "headline": b["headline"],
                        "item_count": 2, "created_at": b["created_at"]}]


def test_generate_force_and_reuse(client, setup):
    generate(client)
    job = generate(client)
    assert job["status"] == "succeeded" and len(setup.calls) == 1
    assert client.get(f"/api/jobs/{job['id']}").json()["result"]["existing"] is True
    forced = generate(client, force=True)
    assert forced["args"] == {"date": DATE, "force": True} and len(setup.calls) == 2


def test_feedback_endpoint(client):
    generate(client)
    item = client.get(f"/api/briefs/{DATE}").json()["items"][0]
    r = client.post(f"/api/briefs/items/{item['id']}/feedback", json={"feedback": "up"})
    assert r.status_code == 200 and r.json()["feedback"] == "up" and r.json()["paper"]["id"] == GRPO
    assert client.post(f"/api/briefs/items/{item['id']}/feedback", json={"feedback": None}).json()["feedback"] is None
    assert client.post(f"/api/briefs/items/{item['id']}/feedback", json={"feedback": "meh"}).status_code == 422
    r = client.post("/api/briefs/items/99999/feedback", json={"feedback": "up"})
    assert r.status_code == 404 and "not found" in r.json()["detail"]


def test_fallback_brief_via_api(client, setup):
    setup.handler = None
    setup.queue(ClaudeError("claude timed out after 1200s"))
    generate(client)
    b = client.get(f"/api/briefs/{DATE}").json()
    assert b["kind"] == "fallback" and b["status"] == "ready" and "timed out" in b["error"]


def test_incomplete_brief_via_api(client, setup):
    """No alphaXiv search in the run: still an AI brief, but `error` says new papers were not searched."""
    real = setup.handler

    def handler(prompt, **kw):
        run = real(prompt, **kw)
        run.tool_calls, run.mcp_status = [], {"claude.ai Alphaxiv": "failed"}
        return run

    setup.handler = handler
    generate(client)
    b = client.get(f"/api/briefs/{DATE}").json()
    assert b["status"] == "ready" and b["kind"] == "ai" and len(b["items"]) == 2
    assert "alphaXiv was not connected" in b["error"] and "no new papers were searched" in b["error"]
    root = _parse(client.get("/feed/briefs.atom").text)
    assert "Incomplete brief" in root.find(f"{A}entry/{A}content").text


def test_regenerate_via_api_keeps_feedback(client):
    generate(client)
    items = client.get(f"/api/briefs/{DATE}").json()["items"]
    client.post(f"/api/briefs/items/{items[1]['id']}/feedback", json={"feedback": "down"})
    generate(client, force=True)
    b = client.get(f"/api/briefs/{DATE}").json()
    assert [(i["id"], i["feedback"]) for i in b["items"]][1] == (items[1]["id"], "down")   # same paper, same row
    assert b["items"][0]["feedback"] is None
    detail = client.get(f"/api/papers/{OPD}").json()
    assert [m["feedback"] for m in detail["brief_mentions"]] == ["down"]


def _parse(text: str) -> ET.Element:
    root = ET.fromstring(text.encode())
    assert root.tag == f"{A}feed"
    return root


def test_atom_feed(client):
    empty = client.get("/feed/briefs.atom")
    assert empty.status_code == 200 and empty.headers["content-type"].startswith("application/atom+xml")
    root = _parse(empty.text)
    assert root.findall(f"{A}entry") == [] and root.findtext(f"{A}updated")

    generate(client)
    generate(client, date="2026-12-07")
    db.conn().execute("INSERT INTO briefs(date, status, created_at) VALUES ('2026-12-06', 'failed', ?)",
                      (db.now_iso(),))
    r = client.get("/feed/briefs.atom")
    root = _parse(r.text)
    assert root.findtext(f"{A}id") == brief.FEED_ID
    assert root.findtext(f"{A}title")
    assert root.findtext(f"{A}author/{A}name") == "Research Assist"
    links = {link.get("rel"): link.get("href") for link in root.findall(f"{A}link")}
    assert links == {"self": "http://testserver/feed/briefs.atom", "alternate": "http://testserver/"}
    entries = root.findall(f"{A}entry")
    assert [e.findtext(f"{A}id") for e in entries] == [
        "tag:research-assist,2026-12-08:brief", "tag:research-assist,2026-12-07:brief"]   # ready only, newest first
    e = entries[0]
    assert e.findtext(f"{A}title") == "Today: <script>alert(1)</script> & variance"    # text, escaped in XML
    assert e.find(f"{A}link").get("href") == "http://testserver/brief/2026-12-08"
    for tag in ("updated", "published"):
        assert e.findtext(f"{A}{tag}").endswith("Z")
    content = e.find(f"{A}content")
    assert content.get("type") == "html"
    html = content.text
    assert "<h2>Focus</h2>" in html and f'href="https://www.alphaxiv.org/abs/{GRPO}"' in html
    assert "<li>K = 8 rollouts</li>" in html and "<strong>this</strong>" in html
    assert "<b>first</b>" not in html and "&lt;b&gt;first&lt;/b&gt;" in html   # raw HTML from the model is escaped
    assert "<script>" not in html
    assert "GRPO with &lt;Variance&gt; Reduction &amp; Friends" in html


def test_atom_uses_public_url(client, monkeypatch):
    monkeypatch.setenv("RA_PUBLIC_URL", "https://box.tail.ts.net:8484/")
    config.reset_config()
    generate(client)
    root = _parse(client.get("/feed/briefs.atom").text)
    assert root.find(f"{A}entry/{A}link").get("href") == "https://box.tail.ts.net:8484/brief/2026-12-08"


def test_render_atom_direct():
    xml = brief.render_atom([], "https://x.example/")
    root = _parse(xml)
    assert xml.startswith('<?xml version="1.0" encoding="utf-8"?>')
    assert {link.get("href") for link in root.findall(f"{A}link")} == {"https://x.example/feed/briefs.atom",
                                                                      "https://x.example/"}
