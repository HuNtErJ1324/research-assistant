"""routes/papers.py through the real app (router order, status codes, shapes)."""

from __future__ import annotations

import pytest

from research_assist import arxiv, db, papers


@pytest.fixture(autouse=True)
def guard(monkeypatch, fake_claude):
    monkeypatch.setattr(papers, "submit_outbox", lambda: None)


@pytest.fixture
def metas(fixture_text):
    return {m.arxiv_id: m for m in arxiv.parse_feed(fixture_text("arxiv_query.xml"))}


@pytest.fixture
def fake_arxiv(monkeypatch, metas):
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda ids: {i: metas[i] for i in ids if i in metas})
    monkeypatch.setattr(arxiv, "search_title", lambda t: None)


@pytest.fixture
def seeded(metas):
    for aid, st in zip(metas, ("to_read", "reading", "inbox"), strict=True):
        papers.upsert_paper({**papers.fields_from_meta(metas[aid]), "source": "import"}, origin="import", status=st)
    papers.upsert_paper({"arxiv_id": "hep-th/9901001", "title": "String Junctions and Their Duals in Heterotic String Theory",
                         "source": "manual", "tags": ["old"]}, origin="ui", status="done")
    return list(metas) + ["hep-th/9901001"]


def test_list_defaults_and_filters(client, seeded):
    r = client.get("/api/papers")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 3 and {i["id"] for i in body["items"]} == {"2501.12948", "2611.30325", "hep-th/9901001"}
    item = next(i for i in body["items"] if i["id"] == "2501.12948")
    assert item["url"] == "https://www.alphaxiv.org/abs/2501.12948" and item["score"] is None
    assert client.get("/api/papers", params={"status": "all"}).json()["total"] == 4
    assert client.get("/api/papers", params={"status": "inbox,done"}).json()["total"] == 2
    assert client.get("/api/papers", params=[("status", "inbox"), ("status", "reading")]).json()["total"] == 2
    assert client.get("/api/papers", params={"status": "bogus"}).status_code == 422
    assert client.get("/api/papers", params={"sort": "bogus"}).status_code == 422
    assert client.get("/api/papers", params={"mode": "bogus", "q": "x"}).status_code == 422
    assert client.get("/api/papers", params={"order": "sideways"}).status_code == 422
    assert client.get("/api/papers", params={"tag": "old"}).json()["total"] == 1
    assert len(client.get("/api/papers", params={"limit": 1000}).json()["items"]) == 3   # clamped, not an error
    assert client.get("/api/papers", params={"q": "zzzunknownzzz"}).json() == {"items": [], "total": 0}


def test_keyword_search_with_snippet(client, seeded):
    r = client.get("/api/papers", params={"q": 'distillation "on-policy" (', "mode": "keyword"})
    body = r.json()
    assert r.status_code == 200 and body["total"] == 1
    assert body["items"][0]["id"] == "2611.30325" and "<mark>" in body["items"][0]["snippet"]


def test_add_paper_created_then_existing(client, fake_arxiv):
    r = client.post("/api/papers", json={"ref": "arXiv:2501.12948v2", "tags": ["RL"], "priority": 1})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["id"] == "2501.12948" and d["tags"] == ["rl"] and d["events"][0]["kind"] == "added"
    r2 = client.post("/api/papers", json={"ref": "https://www.alphaxiv.org/abs/2501.12948"})
    assert r2.status_code == 200 and r2.json()["id"] == "2501.12948"
    pending = db.conn().execute("SELECT count(*) FROM alphaxiv_outbox WHERE status='pending'").fetchone()[0]
    assert pending == 1
    assert client.post("/api/papers", json={"ref": "https://openreview.net/forum?id=1"}).status_code == 400
    r404 = client.post("/api/papers", json={"ref": "2501.99999"})
    assert r404.status_code == 404 and "2501.99999" in r404.json()["detail"]
    assert client.post("/api/papers", json={"ref": "a very specific unknown title"}).status_code == 404


def test_add_paper_promotes_inbox(client, seeded, fake_arxiv):
    r = client.post("/api/papers", json={"ref": "2612.08461", "status": "reading"})
    assert r.status_code == 200 and r.json()["status"] == "reading" and r.json()["started_at"]


def test_get_patch_delete_including_slash_ids(client, seeded):
    r = client.get("/api/papers/hep-th/9901001")
    assert r.status_code == 200 and r.json()["id"] == "hep-th/9901001"
    assert client.get("/api/papers/hep-th%2F9901001").status_code == 200
    assert client.get("/api/papers/2501.12948v2").json()["id"] == "2501.12948"    # version tolerated
    r = client.patch("/api/papers/hep-th/9901001", json={"status": "archived", "rating": 3, "tags": ["A", "a"]})
    assert r.status_code == 200
    d = r.json()
    assert (d["status"], d["rating"], d["tags"]) == ("archived", 3, ["a"])
    assert client.patch("/api/papers/hep-th/9901001", json={"rating": 9}).status_code == 422
    assert client.patch("/api/papers/hep-th/9901001", json={"status": "bogus"}).status_code == 422
    assert client.patch("/api/papers/nope", json={"rating": 1}).status_code == 404
    assert client.get("/api/papers/nope").status_code == 404
    assert client.delete("/api/papers/hep-th/9901001").status_code == 204
    assert client.delete("/api/papers/hep-th/9901001").status_code == 404
    assert client.get("/api/papers/hep-th/9901001").status_code == 404


def test_bulk_route_is_not_swallowed_by_path_route(client, seeded):
    r = client.post("/api/papers/bulk", json={"ids": seeded + ["missing"], "patch": {"priority": 3},
                                              "add_tags": ["batch"]})
    assert r.status_code == 200 and r.json() == {"updated": 4}
    assert client.get("/api/papers/2501.12948").json()["tags"] == ["batch"]
    assert client.post("/api/papers/bulk", json={"ids": [], "patch": {}}).status_code == 422


def test_import_tags_folders(client, seeded, fake_arxiv):
    r = client.post("/api/import", json={"text": "2501.12948\n2612.08461\nnonsense line here ok", "status": "to_read"})
    assert r.status_code == 200
    body = r.json()
    assert body["added"] == [] and len(body["existing"]) == 2 and len(body["unresolved"]) == 1
    assert client.get("/api/tags").json() == [{"tag": "old", "count": 1}]
    assert client.get("/api/folders").json() == []
