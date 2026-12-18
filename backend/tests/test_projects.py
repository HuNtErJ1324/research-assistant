"""projects.py + routes/projects.py: CRUD, repos (GitHub validation via respx), papers + Zotero hook, import,
.bib export, suggestions; PaperSummary/PaperDetail additions and the ?project= filter."""

from __future__ import annotations

import re
from typing import Any

import httpx
import pytest
import respx

from research_assist import (
    arxiv,
    bibtex,
    db,
    embeddings,
    github,
    papers,
    projects,
    zotero,
)


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    """No network: bibtex_fill submissions and alphaXiv pushes are recorded instead of run."""
    fills: list[list[str] | None] = []
    monkeypatch.setattr(bibtex, "submit_fill", lambda ids=None, **kw: fills.append(ids) or 1)
    monkeypatch.setattr(papers, "submit_outbox", lambda: None)
    monkeypatch.setattr(arxiv, "_sleep", lambda s: None)
    github._cache.clear()
    yield fills
    embeddings.reset_backend()


@pytest.fixture
def hook(monkeypatch) -> list[tuple[int, str, str | None]]:
    calls: list[tuple[int, str, str | None]] = []
    monkeypatch.setattr(zotero, "on_project_paper_changed", lambda pid, paper_id, role: calls.append((pid, paper_id, role)),
                        raising=False)
    return calls


def add(pid: str, title: str, *, status: str = "to_read", abstract: str = "", authors: tuple[str, ...] = ("Ann Lee",),
        date: str = "2025-01-01", **kw: Any) -> str:
    fields: dict[str, Any] = {"title": title, "abstract": abstract, "authors": list(authors), "published_date": date,
                              "source": "manual", **kw}
    if arxiv.normalize_arxiv_id(pid) == pid:
        fields["arxiv_id"] = pid
    else:
        fields["id"] = pid
    return papers.upsert_paper(fields, origin="test", status=status)[0]


def create(client, name: str = "RL for Reasoning", **kw: Any) -> dict[str, Any]:
    r = client.post("/api/projects", json={"name": name, **kw})
    assert r.status_code == 201, r.text
    return r.json()


# ------------------------------------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,full", [
    ("octo/rl-lab", "octo/rl-lab"),
    ("https://github.com/octo/rl-lab", "octo/rl-lab"),
    ("http://www.github.com/Octo/RL.Lab.git", "Octo/RL.Lab"),
    ("github.com/octo/rl-lab/tree/main/src?x=1", "octo/rl-lab"),
    ("git@github.com:octo/rl-lab.git", "octo/rl-lab"),
    ("ssh://git@github.com/octo/rl-lab", "octo/rl-lab"),
    ("  <https://github.com/octo/rl-lab#readme>  ", "octo/rl-lab"),
])
def test_normalize_repo(text, full):
    assert projects.normalize_repo(text) == full


@pytest.mark.parametrize("bad", ["octo", "https://gitlab.com/octo/rl", "https://github.com/octo", "a b/c",
                                 "https://github.com/orgs/octo", "octo/.."])
def test_normalize_repo_rejects(bad):
    with pytest.raises(ValueError, match="owner/repo"):
        projects.normalize_repo(bad)


def test_slugify():
    assert projects.slugify("RL for Reasoning!") == "rl-for-reasoning"
    assert projects.slugify("Über-Ölçüm: ß") == "uber-olcum-ss"
    assert projects.slugify("???") == "project"
    assert len(projects.slugify("x" * 200)) == projects.SLUG_MAX


# ------------------------------------------------------------------------------------------------
# CRUD
# ------------------------------------------------------------------------------------------------
def test_project_crud(client):
    p = create(client, "  RL  for Reasoning ", description="Goal: *variance-reduced* GRPO.",
               repos=["octo/rl-lab", "https://github.com/octo/rl-lab", "octo/notes"])
    assert p["name"] == "RL for Reasoning" and p["slug"] == "rl-for-reasoning" and p["status"] == "active"
    assert p["use_in_brief"] is True and p["repo_count"] == 2 and p["paper_count"] == 0
    assert [r["full_name"] for r in p["repos"]] == ["octo/rl-lab", "octo/notes"]
    assert p["repos"][0] == {"full_name": "octo/rl-lab", "html_url": "https://github.com/octo/rl-lab", "description": "",
                             "language": None, "private": False, "summary": None, "last_activity_at": None,
                             "tracked": False}
    assert p["zotero_collection"] is None
    q = create(client, "RL for reasoning", status="paused")
    assert q["slug"] == "rl-for-reasoning-2"
    third = create(client, "Thesis")
    assert client.post("/api/projects", json={"name": "x", "status": "nope"}).status_code == 422
    assert client.post("/api/projects", json={"name": "x", "repos": ["not a repo"]}).status_code == 422
    assert client.post("/api/projects", json={"name": ""}).status_code == 422

    listed = client.get("/api/projects").json()
    assert [x["id"] for x in listed] == [third["id"], p["id"], q["id"]]     # active first, then updated desc
    assert [x["id"] for x in client.get("/api/projects?status=paused").json()] == [q["id"]]
    assert client.get("/api/projects?status=bogus").status_code == 422

    r = client.patch(f"/api/projects/{p['id']}", json={"name": "Thesis", "use_in_brief": False, "status": "archived",
                                                        "description": " new "})
    assert r.status_code == 200
    body = r.json()
    assert body["slug"] == "thesis-2" and body["use_in_brief"] is False and body["status"] == "archived"
    assert body["description"] == "new" and body["updated_at"] >= p["updated_at"]
    assert client.patch("/api/projects/999", json={"name": "x"}).status_code == 404
    assert client.get("/api/projects/999").status_code == 404

    pid = add("2501.12948", "DeepSeek-R1")
    client.post(f"/api/projects/{third['id']}/papers", json={"paper_ids": [pid]})
    assert client.delete(f"/api/projects/{third['id']}").status_code == 204
    assert client.get(f"/api/projects/{third['id']}").status_code == 404
    assert papers.get_paper(pid) is not None                                  # papers stay in the library
    assert client.delete(f"/api/projects/{third['id']}").status_code == 404


def test_zotero_collection_in_summary(client):
    p = create(client)
    db.conn().execute("UPDATE projects SET zotero_collection_key = 'ABCD1234' WHERE id = ?", (p["id"],))
    assert client.get(f"/api/projects/{p['id']}").json()["zotero_collection"] == {"key": "ABCD1234",
                                                                                  "name": "RL for Reasoning"}
    db.conn().execute("INSERT INTO zotero_collections(key, name, synced_at) VALUES ('ABCD1234', 'Thesis refs', ?)",
                      (db.now_iso(),))
    assert client.get("/api/projects").json()[0]["zotero_collection"] == {"key": "ABCD1234", "name": "Thesis refs"}


# ------------------------------------------------------------------------------------------------
# Repos
# ------------------------------------------------------------------------------------------------
def test_repos_without_github_are_accepted_and_joined(client):
    p = create(client)
    r = client.post(f"/api/projects/{p['id']}/repos", json={"repo": "https://github.com/octo/rl-lab.git"})
    assert r.status_code == 200 and [x["full_name"] for x in r.json()["repos"]] == ["octo/rl-lab"]
    again = client.post(f"/api/projects/{p['id']}/repos", json={"repo": "OCTO/RL-LAB"}).json()
    assert again["repo_count"] == 1                                         # same repo (case-insensitive)
    bad = client.post(f"/api/projects/{p['id']}/repos", json={"repo": "https://gitlab.com/a/b"})
    assert bad.status_code == 422 and "owner/repo" in bad.json()["detail"]
    assert client.post("/api/projects/999/repos", json={"repo": "octo/x"}).status_code == 404

    db.conn().execute(
        "INSERT INTO github_projects(full_name, description, language, html_url, private, last_activity_at, summary, "
        "updated_at) VALUES ('octo/RL-lab', 'GRPO trainer', 'Python', 'https://github.com/octo/RL-lab', 1, "
        "'2026-12-07T10:00:00Z', 'A GRPO trainer. You are adding KL control.', ?)", (db.now_iso(),))
    repo = client.get(f"/api/projects/{p['id']}").json()["repos"][0]
    assert repo == {"full_name": "octo/RL-lab", "html_url": "https://github.com/octo/RL-lab", "description": "GRPO trainer",
                    "language": "Python", "private": True, "summary": "A GRPO trainer. You are adding KL control.",
                    "last_activity_at": "2026-12-07T10:00:00Z", "tracked": True}

    r = client.delete(f"/api/projects/{p['id']}/repos/Octo/rl-lab")
    assert r.status_code == 200 and r.json()["repos"] == []
    assert client.delete(f"/api/projects/{p['id']}/repos/octo/rl-lab").status_code == 404


def test_repos_validated_when_github_connected(client):
    github._activate("pat", "octo", "ghp_test")
    p = create(client)
    with respx.mock(assert_all_called=False) as m:
        def repos(request: httpx.Request) -> httpx.Response:
            assert request.headers["authorization"] == "Bearer ghp_test"
            name = request.url.path.removeprefix("/repos/")
            if name.lower() == "octo/rl-lab":
                return httpx.Response(200, json={"full_name": "Octo/RL-Lab", "private": False})
            if name == "octo/flaky":
                return httpx.Response(500, json={"message": "oops"})
            return httpx.Response(404, json={"message": "Not Found"})

        m.get(url__regex=r"https://api\.github\.com/repos/.*").mock(side_effect=repos)
        ok = client.post(f"/api/projects/{p['id']}/repos", json={"repo": "https://github.com/octo/rl-lab"})
        assert ok.status_code == 200 and [r["full_name"] for r in ok.json()["repos"]] == ["Octo/RL-Lab"]
        missing = client.post(f"/api/projects/{p['id']}/repos", json={"repo": "octo/nope"})
        assert missing.status_code == 422 and "GitHub has no repository octo/nope" in missing.json()["detail"]
        assert client.post("/api/projects", json={"name": "x", "repos": ["octo/nope"]}).status_code == 422
        flaky = client.post(f"/api/projects/{p['id']}/repos", json={"repo": "octo/flaky"})
        assert flaky.status_code == 200                                     # GitHub trouble → accept as given
    assert client.get("/api/projects").json()[0]["repo_count"] == 2
    assert projects.linked_repos() == ["octo/flaky", "Octo/RL-Lab"]


# ------------------------------------------------------------------------------------------------
# Papers
# ------------------------------------------------------------------------------------------------
def test_project_papers_roles_order_and_zotero_hook(client, hook, isolate):
    p = create(client)
    a = add("2501.12948", "DeepSeek-R1: Incentivizing Reasoning", authors=("Daya Guo",), date="2025-01-22")
    b = add("2612.08461", "Causally De-duplicated On-Policy Distillation", status="inbox")
    c = add("doi:10.1038/nature14539", "Deep learning", authors=("Yann LeCun",), date="2015")
    bibtex.store_entry(c, "@article{lecun2015deep, title={Deep learning}}", "imported")

    missing = client.post(f"/api/projects/{p['id']}/papers", json={"paper_ids": [a, "9999.99999"]})
    assert missing.status_code == 404 and "9999.99999" in missing.json()["detail"]
    assert client.get(f"/api/projects/{p['id']}").json()["paper_count"] == 0 and hook == []

    r = client.post(f"/api/projects/{p['id']}/papers", json={"paper_ids": ["https://arxiv.org/abs/2501.12948v2", c]})
    assert r.status_code == 200
    r = client.post(f"/api/projects/{p['id']}/papers", json={"paper_ids": [b], "role": "related"})
    body = r.json()
    assert body["paper_count"] == 3 and body["cite_count"] == 2
    assert [(x["paper"]["id"], x["role"]) for x in body["papers"]] == [(c, "cite"), (a, "cite"), (b, "related")]
    keys = {x["paper"]["id"]: x["cite_key"] for x in body["papers"]}
    assert keys == {a: "guo2025deepseek", b: "lee2025causally", c: "lecun2015deep"}
    assert all(x["paper"]["cite_key"] == x["cite_key"] for x in body["papers"])
    assert papers.get_paper(b)["status"] == "to_read"                   # inbox joins the library
    assert hook == [(p["id"], a, "cite"), (p["id"], c, "cite"), (p["id"], b, "related")]
    assert isolate == [[a], [b]]                                          # c already had an entry

    # Re-adding with another role switches it; same role is a no-op.
    client.post(f"/api/projects/{p['id']}/papers", json={"paper_ids": [b], "role": "cite"})
    client.post(f"/api/projects/{p['id']}/papers", json={"paper_ids": [b], "role": "cite"})
    assert hook[3:] == [(p["id"], b, "cite")]

    r = client.patch(f"/api/projects/{p['id']}/papers/{a}", json={"note": " baseline we compare against ", "role": "related"})
    assert r.status_code == 200
    assert r.json()["note"] == "baseline we compare against" and r.json()["role"] == "related"
    assert r.json()["paper"]["id"] == a and r.json()["cite_key"] == "guo2025deepseek"
    assert hook[4:] == [(p["id"], a, "related")]
    client.patch(f"/api/projects/{p['id']}/papers/{a}", json={"note": "only the note"})
    assert len(hook) == 5                                               # note edits don't notify Zotero
    assert client.patch(f"/api/projects/{p['id']}/papers/2611.30325", json={"note": "x"}).status_code == 404

    roles = [(x["paper"]["id"], x["role"]) for x in client.get(f"/api/projects/{p['id']}").json()["papers"]]
    assert [r for _, r in roles] == ["cite", "cite", "related"] and roles[-1][0] == a

    assert client.delete(f"/api/projects/{p['id']}/papers/{a}").status_code == 204
    assert hook[-1] == (p["id"], a, None)
    assert client.delete(f"/api/projects/{p['id']}/papers/{a}").status_code == 404
    assert client.delete(f"/api/projects/999/papers/{a}").status_code == 404


def test_old_style_ids_and_hook_failures_never_break(client, monkeypatch):
    def boom(*a: Any) -> None:
        raise RuntimeError("zotero exploded")

    monkeypatch.setattr(zotero, "on_project_paper_changed", boom, raising=False)
    p = create(client)
    old = add("hep-th/9901001", "Old style paper", authors=("Ed Witten",), date="1999")
    assert client.post(f"/api/projects/{p['id']}/papers", json={"paper_ids": [old]}).status_code == 200
    r = client.patch(f"/api/projects/{p['id']}/papers/hep-th/9901001", json={"role": "related"})
    assert r.status_code == 200 and r.json()["role"] == "related"
    assert client.delete(f"/api/projects/{p['id']}/papers/hep-th/9901001").status_code == 204


def test_zotero_origin_does_not_call_back(hook):
    p = projects.create_project(projects.ProjectCreate(name="Z"))
    a = add("2501.12948", "DeepSeek-R1")
    projects.add_papers(p.id, [a], "cite", origin="zotero")
    projects.update_project_paper(p.id, a, projects.ProjectPaperPatch(role="related"), origin="zotero")
    projects.remove_project_paper(p.id, a, origin="zotero")
    assert hook == []


# ------------------------------------------------------------------------------------------------
# Import, export, suggestions
# ------------------------------------------------------------------------------------------------
IMPORT_TEXT = r"""
2611.30325
@misc{guo2025deepseek, title={DeepSeek-R1}, author={Guo, Daya}, eprint={2501.12948}, archivePrefix={arXiv}, year={2025}}
@book{goodfellow2016deep, title={Deep {L}earning}, author={Goodfellow, Ian and Bengio, Yoshua}, publisher={MIT Press}, year={2016}}
not a reference
"""


def test_import_into_project(client, fixture_text, monkeypatch, hook):
    metas = {m.arxiv_id: m for m in arxiv.parse_feed(fixture_text("arxiv_query.xml"))}
    monkeypatch.setattr(arxiv, "fetch_metadata", lambda ids: {i: metas[i] for i in ids if i in metas})
    existing = add("2611.30325", "Verifiable On-Policy Distillation", status="reading")
    p = create(client)
    r = client.post(f"/api/projects/{p['id']}/import", json={"text": IMPORT_TEXT, "role": "related"})
    assert r.status_code == 200, r.text
    res = r.json()
    assert sorted(x["id"] for x in res["added"]) == ["2501.12948", "bib:goodfellow2016deep"]
    assert [x["id"] for x in res["existing"]] == [existing]
    assert [u["line"] for u in res["unresolved"]] == ["not a reference"]
    assert all(x["status"] == "done" for x in res["added"])               # default status for new papers
    assert papers.get_paper(existing)["status"] == "reading"              # existing papers untouched
    proj = client.get(f"/api/projects/{p['id']}").json()
    assert sorted((x["paper"]["id"], x["role"]) for x in proj["papers"]) == [
        ("2501.12948", "related"), ("2611.30325", "related"), ("bib:goodfellow2016deep", "related")]
    keys = {x["paper"]["id"]: x["cite_key"] for x in proj["papers"]}
    assert keys["2501.12948"] == "guo2025deepseek" and keys["bib:goodfellow2016deep"] == "goodfellow2016deep"
    assert db.conn().execute("SELECT count(*) FROM alphaxiv_outbox").fetchone()[0] == 0   # push_to_alphaxiv false
    assert len(hook) == 3
    assert client.post("/api/projects/999/import", json={"text": "2501.12948"}).status_code == 404


def test_export_endpoint(client, isolate):
    p = create(client, "Thesis: RL {draft}")
    a = add("2501.12948", "DeepSeek-R1: Incentivizing Reasoning", authors=("Daya Guo",), date="2025-01-22")
    b = add("2611.30325", "Verifiable On-Policy Distillation", authors=("Ann Lee",), date="2026-11-30")
    c = add("doi:10.1038/nature14539", "Deep learning", authors=("Yann LeCun",), date="2015")
    bibtex.store_entry(c, "@article{lecun2015deep, title={Deep learning}, journal={Nature}}", "imported")
    client.post(f"/api/projects/{p['id']}/papers", json={"paper_ids": [a, c]})
    client.post(f"/api/projects/{p['id']}/papers", json={"paper_ids": [b], "role": "related"})
    r = client.get(f"/api/projects/{p['id']}/bibtex")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/x-bibtex; charset=utf-8"
    assert r.headers["content-disposition"] == 'attachment; filename="thesis-rl-draft.bib"'
    text = r.text
    assert re.match(r"@comment\{Exported by Research Assist \d{4}-\d{2}-\d{2} — project Thesis: RL \(draft\)\}\n\n", text)
    assert re.findall(r"^@\w+\{([^,\s]+),", text, flags=re.M) == ["guo2025deepseek", "lecun2015deep", "lee2026verifiable"]
    assert client.get(f"/api/projects/{p['id']}/bibtex").text == text   # deterministic
    cite_only = client.get(f"/api/projects/{p['id']}/bibtex?role=cite").text
    assert "(cite only)" in cite_only and "lee2026verifiable" not in cite_only
    assert client.get(f"/api/projects/{p['id']}/bibtex?role=x").status_code == 422
    assert client.get("/api/projects/999/bibtex").status_code == 404
    assert isolate[:2] == [[a], [b]] and sorted(isolate[2]) == sorted([a, b])   # generated on export → queued


@pytest.mark.parametrize("semantic", [True, False])
def test_suggestions(client, semantic):
    if semantic:
        embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed)
    p = create(client, "Reward models", description="Process reward models and verifiers for math reasoning with RL.")
    member = add("2501.00001", "Process reward models for math reasoning")
    client.post(f"/api/projects/{p['id']}/papers", json={"paper_ids": [member]})
    good = add("2501.00002", "Training verifiers and process reward models", abstract="reward models for math reasoning",
               status="inbox")
    ok = add("2501.00003", "Reinforcement learning for math reasoning", abstract="RL with verifiers", status="done")
    add("2501.00004", "Image segmentation with transformers", abstract="vision")
    add("2501.00005", "Process reward models revisited", abstract="reward models reasoning", status="archived")
    r = client.get(f"/api/projects/{p['id']}/suggestions?limit=2")
    assert r.status_code == 200
    ids = [h["id"] for h in r.json()]
    assert ids[0] == good and set(ids) <= {good, ok} and len(ids) == 2
    assert all(h["score"] is not None for h in r.json())
    assert client.get("/api/projects/999/suggestions").status_code == 404
    assert client.get(f"/api/projects/{p['id']}/suggestions?limit=0").status_code == 422


# ------------------------------------------------------------------------------------------------
# Papers API additions
# ------------------------------------------------------------------------------------------------
def test_paper_fields_detail_and_project_filter(client):
    p = create(client, "Thesis")
    q = create(client, "Side quest")
    a = add("2501.12948", "DeepSeek-R1", authors=("Daya Guo",), date="2025-01-22")
    b = add("2612.08461", "Causally De-duplicated On-Policy Distillation")
    add("2611.30325", "Verifiable On-Policy Distillation")
    client.post(f"/api/projects/{p['id']}/papers", json={"paper_ids": [a, b]})
    client.post(f"/api/projects/{q['id']}/papers", json={"paper_ids": [a], "role": "related"})
    bibtex.store_entry(a, "@inproceedings{x, title={DeepSeek-R1}, booktitle={ICLR 2026}, doi={10.1/ABC}}", "user")

    d = client.get(f"/api/papers/{a}").json()
    assert d["projects"] == [{"id": q["id"], "name": "Side quest", "role": "related"},
                             {"id": p["id"], "name": "Thesis", "role": "cite"}]
    assert d["cite_key"] == "guo2025deepseek" and d["venue"] == "ICLR 2026" and d["doi"] == "10.1/abc"
    assert d["zotero_key"] is None and d["zotero_url"] is None

    db.conn().execute("INSERT INTO zotero_items(item_key, paper_id, version, synced_at) VALUES ('ITEM1', ?, 3, ?)",
                      (a, db.now_iso()))
    d = client.get(f"/api/papers/{a}").json()
    assert d["zotero_key"] == "ITEM1" and d["zotero_url"] is None          # no username yet
    db.set_kv("zotero", {"username": "octo", "user_id": 1})
    assert client.get(f"/api/papers/{a}").json()["zotero_url"] == "https://www.zotero.org/octo/items/ITEM1"

    listed = client.get(f"/api/papers?project={p['id']}").json()
    assert listed["total"] == 2 and {h["id"] for h in listed["items"]} == {a, b}
    assert {h["cite_key"] for h in listed["items"]} == {"guo2025deepseek", "lee2025causally"}
    searched = client.get(f"/api/papers?project={q['id']}&q=distillation&mode=keyword").json()
    assert searched["total"] == 0
    assert client.get(f"/api/papers?project={q['id']}&q=deepseek&mode=keyword").json()["total"] == 1
    assert client.get("/api/papers?project=999").status_code == 404
