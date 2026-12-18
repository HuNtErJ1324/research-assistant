"""documents.py, passages.py and routes/documents.py: notes, mirrored documents, passage search, search-all."""

from __future__ import annotations

from typing import Any

import pytest

from research_assist import db, documents, embeddings, papers, passages, projects
from research_assist.models import DocumentCreate, DocumentPatch, ProjectCreate


@pytest.fixture(autouse=True)
def hermetic(monkeypatch):
    """No Zotero notifications; a deterministic embedder instead of the model."""
    monkeypatch.setattr(projects, "_notify_zotero", lambda *a, **k: None)
    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed)
    passages.reset_cache()
    yield
    embeddings.reset_backend()
    passages.reset_cache()


def add(pid: str, title: str, *, status: str = "to_read", **extra: Any) -> str:
    fields = {"arxiv_id": pid, "title": title, "abstract": "", "authors": ["Ann Lee"],
              "published_date": "2025-01-05", "source": "manual", **extra}
    return papers.upsert_paper(fields, origin="test", status=status)[0]


@pytest.fixture
def lib() -> dict[str, Any]:
    grpo = add("2501.00001", "Group relative policy optimization")
    db.conn().execute("UPDATE papers SET cite_key = 'shao2024grpo' WHERE id = ?", (grpo,))
    dpo = add("2305.18290", "Direct Preference Optimization", doi="10.5555/dpo")
    inbox = add("2501.00004", "A suggested paper about rollouts", status="inbox")
    project = projects.create_project(ProjectCreate(name="Thesis")).id
    return {"grpo": grpo, "dpo": dpo, "inbox": inbox, "project": project}


PAGE_1 = ("Introduction. We train policies with group relative advantages instead of a value network. "
          "The baseline is the mean reward of the group.")
PAGE_2 = ("Results. On GSM8K the rollout budget matters more than model size. Entropy collapse appears "
          "after two thousand steps unless the clip ratio is raised.")


# ------------------------------------------------------------------------------------------------
# Chunking
# ------------------------------------------------------------------------------------------------
def test_chunks_never_span_pages_and_join_hyphenation():
    long_page = " ".join(f"Sentence number {i} talks about reward models." for i in range(80))
    rows = passages.chunk_pages(["Intro-\nduction to policy\ngradients.", long_page, ""])
    assert rows[0] == (1, "Introduction to policy gradients.")
    page2 = [t for p, t in rows if p == 2]
    assert len(page2) >= 2 and all(len(t) <= passages.CHUNK_CHARS + passages.MIN_CHUNK_CHARS for t in page2)
    assert {p for p, _ in rows} == {1, 2}            # an empty page has no chunks
    assert passages.chunk_pages(["just one text"]) == [(None, "just one text")]


def test_paper_pages_reassemble_from_chunks(lib):
    assert passages.replace_paper_chunks(lib["grpo"], [PAGE_1, PAGE_2]) == 2
    assert passages.paper_page_count(lib["grpo"]) == 2
    assert passages.paper_pages(lib["grpo"], 2) == [(2, PAGE_2)]
    assert passages.replace_paper_chunks(lib["grpo"], [PAGE_1]) == 1      # replaces, not appends
    assert passages.paper_page_count(lib["grpo"]) == 1


# ------------------------------------------------------------------------------------------------
# Passage search
# ------------------------------------------------------------------------------------------------
def test_passage_search_keyword_with_pages_and_filters(lib):
    passages.replace_paper_chunks(lib["grpo"], [PAGE_1, PAGE_2])
    passages.replace_paper_chunks(lib["dpo"], ["We optimise preferences directly. Entropy is not discussed."])
    out = passages.search_passages("entropy collapse", mode="keyword")
    assert out.total >= 1
    top = out.items[0]
    assert top.paper is not None and top.paper.id == lib["grpo"] and top.page == 2 and top.document is None
    assert "<mark>" in (top.snippet or "") and top.text == PAGE_2
    only = passages.search_passages("entropy", paper_id=lib["dpo"], mode="keyword")
    assert [p.paper.id for p in only.items] == [lib["dpo"]]
    assert passages.search_passages("entropy", kind="document", mode="keyword").total == 0
    assert passages.search_passages("   ").total == 0


def test_passage_search_semantic_after_embedding(lib):
    passages.replace_paper_chunks(lib["grpo"], [PAGE_1, PAGE_2])
    assert passages.chunk_counts() == (2, 0)
    assert passages.embed_pending() == 2
    assert passages.chunk_counts() == (2, 2)
    out = passages.search_passages("rollout budget model size GSM8K", mode="semantic")
    assert out.items and out.items[0].page == 2


def test_passages_embed_job(lib):
    passages.replace_paper_chunks(lib["grpo"], [PAGE_1])
    from research_assist import jobs

    job = jobs.get_job(jobs.submit("passages_embed", trigger="manual"))
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["embedded"] == 1 and passages.chunk_counts() == (1, 1)


def test_passages_embed_job_rests_between_batches(lib, monkeypatch):
    """Long embedding runs must not pin the CPU (a small server can reach its thermal limit)."""
    rests: list[float] = []
    monkeypatch.setattr(passages, "_sleep", rests.append)
    monkeypatch.setattr(passages, "EMBED_BATCH", 2)
    passages.replace_paper_chunks(lib["grpo"], [f"Page {i} about rollouts." for i in range(5)])
    from research_assist import jobs

    job = jobs.get_job(jobs.submit("passages_embed", trigger="manual"))
    assert job["status"] == "succeeded" and job["result"]["embedded"] == 5
    assert len(rests) == 2 and all(0 <= r <= 30 for r in rests)        # after each full batch, not the last
    rests.clear()
    passages.replace_paper_chunks(lib["dpo"], ["x " * 50, "y " * 50, "z " * 50])
    assert passages.embed_pending() == 3 and rests == []                # direct calls don't rest


def test_passage_search_scoped_to_project(lib):
    note = documents.create_note(DocumentCreate(title="Ablations", body="Clip ratio ablation results.",
                                                project_id=lib["project"]))
    documents.create_note(DocumentCreate(title="Elsewhere", body="Clip ratio in another project."))
    passages.replace_paper_chunks(lib["dpo"], ["The clip ratio is irrelevant for DPO."])
    passages.replace_paper_chunks(lib["grpo"], ["The clip ratio matters for GRPO."])
    projects.add_papers(lib["project"], [lib["dpo"]])
    out = passages.search_passages("clip ratio", project_id=lib["project"], mode="keyword")
    found = {(p.document.id if p.document else p.paper.id) for p in out.items}
    assert found == {note.id, lib["dpo"]}       # the project's notes and its papers' full texts only


# ------------------------------------------------------------------------------------------------
# Notes over HTTP
# ------------------------------------------------------------------------------------------------
def test_note_crud_over_http(client, lib):
    r = client.post("/api/documents", json={"title": "  Reading  notes ", "body": "GRPO drops the critic.",
                                            "project_id": lib["project"], "paper_ids": ["arXiv:2501.00001"]})
    assert r.status_code == 201, r.text
    doc = r.json()
    assert doc["title"] == "Reading notes" and doc["kind"] == "note" and doc["editable"] is True
    assert doc["origin"] == "ui" and doc["project"]["name"] == "Thesis"
    assert [(p["paper"]["id"], p["relation"]) for p in doc["papers"]] == [(lib["grpo"], "about")]

    # the note shows up on its paper and its project, and in passage search
    detail = client.get(f"/api/papers/{lib['grpo']}").json()
    assert [d["id"] for d in detail["documents"]] == [doc["id"]]
    proj = client.get(f"/api/projects/{lib['project']}").json()
    assert [d["id"] for d in proj["documents"]] == [doc["id"]]
    hit = client.get("/api/passages", params={"q": "critic"}).json()["items"][0]
    assert hit["document"]["id"] == doc["id"] and hit["paper"] is None

    r = client.patch(f"/api/documents/{doc['id']}", json={"body": "GRPO drops the value network.",
                                                          "paper_ids": [lib["dpo"]], "project_id": None})
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["project"] is None and [p["paper"]["id"] for p in doc["papers"]] == [lib["dpo"]]
    # re-chunked: the old wording is gone (the one chunk left may still be a weak semantic neighbour)
    assert all("critic" not in p["text"] for p in client.get("/api/passages", params={"q": "critic"}).json()["items"])
    assert client.get("/api/passages", params={"q": "value network"}).json()["items"][0]["document"]["id"] == doc["id"]

    assert client.delete(f"/api/documents/{doc['id']}").status_code == 204
    assert client.get(f"/api/documents/{doc['id']}").status_code == 404
    assert client.get("/api/passages", params={"q": "value network"}).json()["total"] == 0


def test_note_errors_over_http(client, lib):
    assert client.post("/api/documents", json={"title": "x", "paper_ids": ["2999.99999"]}).status_code == 404
    assert client.post("/api/documents", json={"title": "x", "project_id": 999}).status_code == 404
    assert client.post("/api/documents", json={"title": "   "}).status_code == 422
    assert client.patch("/api/documents/999", json={"body": "x"}).status_code == 404
    assert client.delete("/api/documents/999").status_code == 404
    assert client.get("/api/documents", params={"kind": "nope"}).status_code == 422
    assert client.get("/api/documents", params={"paper": "2999.99999"}).status_code == 404
    assert client.get("/api/passages", params={"q": "x", "project": 999}).status_code == 404


def test_append_to_note(lib):
    note = documents.create_note(DocumentCreate(title="Log", body="day one"), origin="mcp")
    assert note.origin == "mcp"
    assert documents.append_to_note(note.id, "  day two ").body == "day one\n\nday two"
    empty = documents.create_note(DocumentCreate(title="Empty"))
    assert documents.append_to_note(empty.id, "first").body == "first"


def test_note_without_changes_keeps_updated_at(lib):
    note = documents.create_note(DocumentCreate(title="Same", body="body"))
    again = documents.update_note(note.id, DocumentPatch(title="Same", body="body"))
    assert again.updated_at == note.updated_at


# ------------------------------------------------------------------------------------------------
# Mirrored documents
# ------------------------------------------------------------------------------------------------
def make_source(kind: str = "git", ref: str = "https://example.org/paper.git") -> int:
    now = db.now_iso()
    cur = db.conn().execute(
        "INSERT INTO doc_sources(kind, ref, name, created_at) VALUES (?, ?, ?, ?)",
        (kind, ref, "Paper repo", now),
    )
    return int(cur.lastrowid)


def test_synced_documents_upsert_and_prune(lib):
    src = make_source()
    doc_id, changed = documents.upsert_synced(kind="latex", source_id=src, external_id="main.tex", title="main.tex",
                                              body="\\section{Intro} GRPO \\cite{shao2024grpo}", format="latex",
                                              origin="git")
    assert changed
    assert documents.upsert_synced(kind="latex", source_id=src, external_id="main.tex", title="main.tex",
                                   body="\\section{Intro} GRPO \\cite{shao2024grpo}", format="latex",
                                   origin="git") == (doc_id, False)
    other, _ = documents.upsert_synced(kind="latex", source_id=src, external_id="old.tex", title="old.tex",
                                       body="old", format="latex", origin="git")
    doc = documents.require(doc_id)
    assert doc.editable is False and doc.source is not None and doc.source.name == "Paper repo"
    assert passages.search_passages("Intro GRPO", document_id=doc_id, mode="keyword").total == 1

    assert documents.delete_synced(src, {"main.tex"}) == 1
    assert documents.get_document(other) is None and documents.get_document(doc_id) is not None
    with pytest.raises(ValueError):
        documents.upsert_synced(kind="note", source_id=src, external_id="x", title="x", body="", origin="git")


def test_synced_documents_are_read_only_over_http(client, lib):
    src = make_source()
    doc_id, _ = documents.upsert_synced(kind="gdoc", source_id=src, external_id="abc", title="Draft",
                                        body="text", origin="gdrive")
    assert client.patch(f"/api/documents/{doc_id}", json={"body": "edit"}).status_code == 409
    assert client.delete(f"/api/documents/{doc_id}").status_code == 409
    assert client.get(f"/api/documents/{doc_id}").json()["body"] == "text"


def test_list_documents_filters_and_keyword(client, lib):
    a = documents.create_note(DocumentCreate(title="Rollout budgets", body="more samples per prompt",
                                             paper_ids=[lib["grpo"]]))
    documents.create_note(DocumentCreate(title="Other", body="unrelated", project_id=lib["project"]))
    src = make_source()
    documents.upsert_synced(kind="latex", source_id=src, external_id="main.tex", title="main.tex",
                            body="rollout section", format="latex", origin="git")
    out = client.get("/api/documents", params={"q": "rollout"}).json()
    assert out["total"] == 2 and out["items"][0]["id"] == a.id        # title matches weigh more
    assert client.get("/api/documents", params={"kind": "latex"}).json()["total"] == 1
    assert client.get("/api/documents", params={"project": lib["project"]}).json()["total"] == 1
    assert [d["id"] for d in client.get("/api/documents", params={"paper": lib["grpo"]}).json()["items"]] == [a.id]
    assert client.get("/api/documents", params={"source": src}).json()["total"] == 1
    assert client.get("/api/documents", params={"q": "\"\""}).json()["total"] == 0


# ------------------------------------------------------------------------------------------------
# Citations in manuscripts
# ------------------------------------------------------------------------------------------------
def test_cited_papers_from_latex_and_bibtex(lib):
    tex = r"As in \citep[p.~3]{shao2024grpo, unknown} and arXiv:2305.18290v2, see \cite{missing}."
    assert documents.cited_papers(tex, "latex") == [lib["grpo"], lib["dpo"]]
    bib = """
    @article{rafailov2023, title={Direct Preference Optimization}, doi={10.5555/DPO}}
    @misc{x, title={Group Relative Policy {O}ptimization}}
    @misc{y, title={Not in the library}}
    """
    assert sorted(documents.cited_papers(bib, "bibtex")) == sorted([lib["dpo"], lib["grpo"]])
    assert documents.cited_papers("@article{broken", "bibtex") == []


# ------------------------------------------------------------------------------------------------
# Everything at once
# ------------------------------------------------------------------------------------------------
def test_search_everything(client, lib):
    passages.replace_paper_chunks(lib["dpo"], ["Rollouts are not needed for preference optimisation."])
    note = documents.create_note(DocumentCreate(title="Rollout ideas", body="Try 16 rollouts per prompt."))
    out = client.get("/api/search", params={"q": "rollouts", "limit": 5}).json()
    assert lib["inbox"] not in [p["id"] for p in out["papers"]]        # suggestions are not the library
    assert {p["paper"]["id"] for p in out["passages"] if p["paper"]} == {lib["dpo"]}
    assert [d["id"] for d in out["documents"]] == [note.id]
    assert client.get("/api/search", params={"q": " "}).json() == {"papers": [], "passages": [], "documents": []}
