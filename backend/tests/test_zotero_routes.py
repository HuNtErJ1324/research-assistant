"""routes/zotero.py: status, connect (good / bad / read-only / no-library key), disconnect, collections,
project links (existing collection, create, unlink) and the job trigger — all against the fake Zotero."""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from test_zotero_support import (
    KEY,
    UID,
    USERNAME,
    FakeZotero,
    add_project_paper,
    key_info,
    make_project,
    outbox,
    project_papers,
    set_connected,
)

from research_assist import arxiv, config, db, jobs, papers, zotero

C_ROOT, C_CHILD, C_OTHER = "AAAA2345", "BBBB3456", "CCCC4567"


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    monkeypatch.setattr(jobs.JobContext, "chain", lambda self, kind, args=None: None)
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda ids: {})
    monkeypatch.setattr(zotero, "_sleep", lambda s: None)
    monkeypatch.setattr(zotero, "_not_before", 0.0)


@pytest.fixture
def zot():
    fake = FakeZotero()
    fake.add_collection(C_ROOT, "Thesis")
    fake.add_collection(C_CHILD, "Background", parent=C_ROOT)
    fake.add_collection(C_OTHER, "Agents")
    fake.add_item("ITEM2345", {"itemType": "preprint", "title": "DeepSeek-R1", "archiveID": "arXiv:2501.12948",
                               "collections": [C_CHILD]})
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as m:
        m.route(host="api.zotero.org").mock(side_effect=fake)
        yield fake


def connect(client, key: str = KEY, **body):
    return client.post("/api/zotero/connect", json={"api_key": key, **body})


def test_status_when_not_connected(client):
    r = client.get("/api/zotero")
    assert r.status_code == 200
    assert r.json() == {
        "connected": False, "username": None, "user_id": None, "can_write": False, "default_status": "to_read",
        "last_sync_at": None, "last_sync_status": None, "last_error": None, "item_count": 0,
        "collection_count": 0, "pending_push": 0, "failed_push": 0,
    }


def test_connect_good_key_stores_secret_and_syncs(client, zot):
    r = connect(client, default_status="done")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["connected"] and body["username"] == USERNAME and body["user_id"] == UID and body["can_write"]
    assert body["default_status"] == "done" and KEY not in r.text
    assert config.read_secret("zotero_api_key") == KEY
    assert KEY not in json.dumps(db.get_kv("zotero"))
    # the sync was submitted (runs inline in tests)
    status = client.get("/api/zotero").json()
    assert status["last_sync_status"] == "succeeded" and status["item_count"] == 1 and status["collection_count"] == 3
    assert papers.get_paper("2501.12948")["status"] == "done"
    assert zot.calls("GET", r"^/keys/")[0].url.path == f"/keys/{KEY}"


def test_connect_bad_key_is_400_and_stores_nothing(client, zot):
    r = connect(client, key="WrongKeyWrongKeyWrong123")
    assert r.status_code == 400 and "doesn't accept this API key" in r.json()["detail"]
    assert "WrongKey" not in r.text
    assert config.read_secret("zotero_api_key") is None and db.get_kv("zotero") is None
    r = connect(client, key="not a key with spaces")
    assert r.status_code == 400 and "doesn't look like a Zotero API key" in r.json()["detail"]
    assert connect(client, key="short").status_code == 422


def test_connect_read_only_and_no_library_keys(client, zot):
    zot.keys[KEY] = key_info(write=False)
    body = connect(client).json()
    assert body["connected"] and body["can_write"] is False
    zot.keys[KEY] = key_info(library=False, write=False)
    r = connect(client)
    assert r.status_code == 400 and "Allow library access" in r.json()["detail"]


def test_connect_when_zotero_unreachable_is_502(client, zot):
    for _ in range(zotero.MAX_RETRIES + 1):
        zot.inject("GET", f"/keys/{KEY}", httpx.Response(503, text="maintenance"))
    r = connect(client)
    assert r.status_code == 502 and "HTTP 503" in r.json()["detail"] and KEY not in r.text


def test_reconnect_other_account_drops_mirror(client, zot):
    assert connect(client).status_code == 200
    project = make_project("Thesis", C_ROOT)
    other = {**key_info(), "userID": UID + 1, "username": "someone-else"}
    zot.keys["OtherKeyOtherKeyOther123"] = other
    with respx.mock(assert_all_called=False) as m:   # the other account's library is empty: skip its sync
        m.route(host="api.zotero.org", path__startswith="/keys/").mock(side_effect=zot)
        m.route(host="api.zotero.org").mock(return_value=httpx.Response(200, json=[], headers={"Total-Results": "0"}))
        assert connect(client, key="OtherKeyOtherKeyOther123").json()["username"] == "someone-else"
    assert db.conn().execute("SELECT count(*) FROM zotero_items").fetchone()[0] == 0
    assert db.conn().execute("SELECT zotero_collection_key FROM projects WHERE id = ?", (project,)).fetchone()[0] is None


def test_disconnect_forgets_everything_but_papers(client, zot):
    connect(client)
    project = make_project("Thesis")
    assert client.post(f"/api/projects/{project}/zotero", json={"collection_key": C_CHILD}).status_code == 200
    add_project_paper(project, "2501.12948", "related")
    zotero.on_project_paper_changed(project, "2501.12948", "related")
    r = client.post("/api/zotero/disconnect")
    assert r.status_code == 200
    assert r.json()["connected"] is False and r.json()["username"] is None and r.json()["item_count"] == 0
    assert config.read_secret("zotero_api_key") is None and db.get_kv("zotero") is None
    for table in ("zotero_items", "zotero_collections", "zotero_outbox"):
        assert db.conn().execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert db.conn().execute("SELECT zotero_collection_key FROM projects WHERE id = ?", (project,)).fetchone()[0] is None
    assert papers.get_paper("2501.12948") is not None and project_papers(project) == {"2501.12948": "related"}


def test_collections_listing(client, zot):
    connect(client)
    project = make_project("Thesis")
    client.post(f"/api/projects/{project}/zotero", json={"collection_key": C_ROOT})
    r = client.get("/api/zotero/collections")
    assert r.status_code == 200
    assert r.json() == [
        {"key": C_OTHER, "name": "Agents", "parent_key": None, "item_count": 0, "project_id": None},
        {"key": C_ROOT, "name": "Thesis", "parent_key": None, "item_count": 0, "project_id": project},
        {"key": C_CHILD, "name": "Background", "parent_key": C_ROOT, "item_count": 1, "project_id": None},
    ]


def test_link_existing_collection_reconciles(client, zot):
    connect(client)
    project = make_project("Thesis")
    papers.upsert_paper({"arxiv_id": "2601.00001", "title": "Local citation"}, origin="ui")
    add_project_paper(project, "2601.00001", "cite")
    zot.requests.clear()
    r = client.post(f"/api/projects/{project}/zotero", json={"collection_key": C_CHILD})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == project and body["zotero_collection"] == {"key": C_CHILD, "name": "Background"}
    # Zotero → project: the collection's items became citations; project → Zotero: local cite pushed
    assert project_papers(project) == {"2501.12948": "cite", "2601.00001": "cite"}
    (post,) = zot.calls("POST", r"/items$")
    assert json.loads(post.content)[0]["collections"] == [C_CHILD]
    assert [o["status"] for o in outbox()] == ["done"]


def test_link_errors(client, zot):
    project = make_project("Thesis")
    r = client.post(f"/api/projects/{project}/zotero", json={"collection_key": C_ROOT})
    assert r.status_code == 400 and "connect Zotero first" in r.json()["detail"]
    connect(client)
    assert client.post("/api/projects/999/zotero", json={"collection_key": C_ROOT}).status_code == 404
    r = client.post(f"/api/projects/{project}/zotero", json={"collection_key": "NOPE2345"})
    assert r.status_code == 400 and "unknown Zotero collection" in r.json()["detail"]
    assert client.post(f"/api/projects/{project}/zotero", json={}).status_code == 400
    assert client.post(f"/api/projects/{project}/zotero", json={"collection_key": C_ROOT, "create": True}).status_code == 400
    other = make_project("Other")
    assert client.post(f"/api/projects/{other}/zotero", json={"collection_key": C_ROOT}).status_code == 200
    r = client.post(f"/api/projects/{project}/zotero", json={"collection_key": C_ROOT})
    assert r.status_code == 409 and "already linked to project 'Other'" in r.json()["detail"]


def test_create_collection_endpoint(client, zot):
    connect(client)
    project = make_project("Agentic RL")
    r = client.post(f"/api/projects/{project}/zotero", json={"create": True})
    assert r.status_code == 200, r.text
    coll = r.json()["zotero_collection"]
    assert coll["name"] == "Agentic RL" and coll["key"] in zot.collections
    assert any(c["key"] == coll["key"] and c["project_id"] == project for c in client.get("/api/zotero/collections").json())


def test_create_collection_needs_write_access(client, zot):
    zot.keys[KEY] = key_info(write=False)
    connect(client)
    project = make_project("Agentic RL")
    r = client.post(f"/api/projects/{project}/zotero", json={"create": True})
    assert r.status_code == 400 and "read-only" in r.json()["detail"]
    assert not zot.calls("POST")


def test_unlink(client, zot):
    connect(client)
    project = make_project("Thesis")
    client.post(f"/api/projects/{project}/zotero", json={"collection_key": C_CHILD})
    r = client.delete(f"/api/projects/{project}/zotero")
    assert r.status_code == 200 and r.json()["zotero_collection"] is None
    assert project_papers(project) == {"2501.12948": "cite"}      # papers stay
    assert client.delete("/api/projects/999/zotero").status_code == 404


def test_project_paper_changes_flow_to_zotero(client, zot):
    """End to end through the projects API: cite → item created in the collection; remove → taken out."""
    connect(client)
    project = make_project("Thesis")
    client.post(f"/api/projects/{project}/zotero", json={"collection_key": C_OTHER})
    papers.upsert_paper({"arxiv_id": "2601.00002", "title": "Agents survey"}, origin="ui")
    r = client.post(f"/api/projects/{project}/papers", json={"paper_ids": ["2601.00002"], "role": "cite"})
    assert r.status_code == 200, r.text
    (post,) = zot.calls("POST", r"/items$")
    assert json.loads(post.content)[0]["archiveID"] == "arXiv:2601.00002"
    new_key = "NEW00001"
    assert zot.items[new_key]["data"]["collections"] == [C_OTHER]
    detail = client.get("/api/papers/2601.00002").json()
    assert detail["zotero_key"] == new_key
    assert detail["zotero_url"] == f"https://www.zotero.org/{USERNAME}/items/{new_key}"
    assert client.delete(f"/api/projects/{project}/papers/2601.00002").status_code == 204
    assert zot.items[new_key]["data"]["collections"] == [] and new_key in zot.items


def test_jobs_are_triggerable(client, zot):
    set_connected()
    r = client.post("/api/jobs/zotero_sync")
    assert r.status_code == 202 and r.json()["kind"] == "zotero_sync"
    assert jobs.get_job(r.json()["id"])["status"] == "succeeded"
    r = client.post("/api/jobs/zotero_push")
    assert r.status_code == 202 and jobs.get_job(r.json()["id"])["status"] == "succeeded"
