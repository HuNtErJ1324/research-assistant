"""importer.py + library_jobs.py: parsing, resolution, limits, pushes, enrich/embed jobs."""

from __future__ import annotations

import httpx
import pytest
import respx

from research_assist import arxiv, db, embeddings, importer, jobs, library_jobs, papers
from research_assist.models import AddPaperRequest, ImportRequest, PaperPatch


@pytest.fixture(autouse=True)
def guard(monkeypatch, fake_claude):
    pushes: list[int] = []
    monkeypatch.setattr(papers, "submit_outbox", lambda: pushes.append(1))
    monkeypatch.setattr(arxiv, "_sleep", lambda s: None)
    yield pushes
    embeddings.reset_backend()


@pytest.fixture
def metas(fixture_text):
    return {m.arxiv_id: m for m in arxiv.parse_feed(fixture_text("arxiv_query.xml"))}


@pytest.fixture
def fake_arxiv(monkeypatch, metas):
    """fetch_metadata / search_title backed by the fixture; records calls."""
    calls: dict[str, list] = {"fetch": [], "title": []}

    def fetch(ids):
        calls["fetch"].append(list(ids))
        return {i: metas[i] for i in (arxiv.normalize_arxiv_id(x) for x in ids) if i in metas}

    def title(t):
        calls["title"].append(t)
        for m in metas.values():
            if arxiv.title_similarity(t, m.title) >= 0.9:
                return m
        return None

    monkeypatch.setattr(arxiv, "fetch_metadata", fetch)
    monkeypatch.setattr(arxiv, "search_title", title)
    return calls


def outbox_pending():
    return [r["paper_id"] for r in db.conn().execute("SELECT paper_id FROM alphaxiv_outbox WHERE status='pending'")]


BIBTEX = r"""
@article{guo2025deepseek,
  title={DeepSeek-R1: Incentivizing Reasoning Capability in {LLMs} via Reinforcement Learning},
  author={Guo, Daya and others},
  journal={arXiv preprint arXiv:2501.12948},
  year={2025}
}
@misc{shi2026verifiable,
  title = "Verifiable On-Policy {Distillation}",
  eprint = {2611.30325v2}, archivePrefix = {arXiv},
}
@inproceedings{vaswani2017attention,
  title={Attention is All you Need},
  booktitle={NeurIPS},
  url={https://proceedings.neurips.cc/paper/7181}
}
@comment{ignore me @article{nested}}
@article{nourl, author = {Nobody}}
"""


def test_parse_lines():
    text = """
    # my reading list
    // another comment
    % latex comment
    2501.12948v2
    - https://arxiv.org/abs/2612.08461
    1. https://www.alphaxiv.org/overview/2611.30325
    [3] 10.48550/arXiv.2501.12948
    2501.12948 DeepSeek-R1 (duplicate)
    https://openreview.net/forum?id=xyz
    doi:10.1145/3442188.3445922
    Causally De-duplicated On-Policy Distillation
    too short
    """
    refs = importer.parse_references(text)
    assert [(r.arxiv_id, r.url, r.title) for r in refs] == [
        ("2501.12948", None, None),
        ("2612.08461", None, None),
        ("2611.30325", None, None),
        (None, "https://openreview.net/forum?id=xyz", None),
        (None, "https://doi.org/10.1145/3442188.3445922", None),
        (None, None, "Causally De-duplicated On-Policy Distillation"),
        (None, None, None),
    ]
    assert refs[-1].line == "too short"


def test_parse_bibtex():
    refs = importer.parse_references(BIBTEX + "\n2612.08461\n")
    got = [(r.arxiv_id, r.title, r.url) for r in refs]
    assert got == [
        ("2501.12948", None, None),
        ("2611.30325", None, None),
        (None, "Attention is All you Need", None),
        (None, None, None),
        ("2612.08461", None, None),
    ]
    assert refs[0].line.startswith("@article{guo2025deepseek}")


def test_import_end_to_end(fake_arxiv, guard):
    papers.upsert_paper({"arxiv_id": "2612.08461", "title": "Causally", "source": "brief"}, origin="brief", status="inbox")
    papers.upsert_paper({"arxiv_id": "2611.30325", "title": "Verifiable On-Policy Distillation", "source": "alphaxiv"},
                        origin="alphaxiv_sync", status="done")
    text = "\n".join([
        "2501.12948", "arXiv:2612.08461v1", "Verifiable On-Policy Distillation",
        "2501.99999", "https://openreview.net/forum?id=xyz", "an unknown paper title here", "xx",
    ])
    res = importer.import_references(ImportRequest(text=text, status="to_read", tags=["Imported"]))
    assert [p.id for p in res.added] == ["2501.12948"]
    assert sorted(p.id for p in res.existing) == ["2611.30325", "2612.08461"]
    assert res.added[0].tags == ["imported"] and res.added[0].source == "import"
    existing = {p.id: p for p in res.existing}
    assert existing["2612.08461"].status == "to_read"          # inbox promoted
    assert existing["2611.30325"].status == "done"             # left unchanged
    reasons = {u.line: u.reason for u in res.unresolved}
    assert reasons["2501.99999"] == "arXiv has no paper 2501.99999"
    assert reasons["https://openreview.net/forum?id=xyz"].startswith("not an arXiv paper")
    assert reasons["an unknown paper title here"].startswith("no arXiv paper")
    assert reasons["xx"].startswith("not recognised")
    assert fake_arxiv["fetch"] == [["2501.12948", "2501.99999"]]     # one batch, known papers skipped
    assert fake_arxiv["title"] == ["an unknown paper title here"]      # local title match needs no lookup
    assert sorted(outbox_pending()) == ["2501.12948", "2612.08461"] and guard == [1]
    detail = papers.get_detail("2501.12948")
    assert [(e.kind, e.origin) for e in detail.events] == [("added", "import")]


def test_import_without_push_or_two_way(fake_arxiv, guard):
    importer.import_references(ImportRequest(text="2501.12948", push_to_alphaxiv=False))
    db.update_settings({"alphaxiv_two_way_sync": False})
    importer.import_references(ImportRequest(text="2612.08461"))
    assert outbox_pending() == [] and guard == []


def test_import_title_lookup_cap(fake_arxiv, monkeypatch):
    monkeypatch.setattr(importer, "MAX_TITLE_LOOKUPS", 2)
    titles = [f"some paper number {i} title" for i in range(4)]
    res = importer.import_references(ImportRequest(text="\n".join(titles)))
    assert len(fake_arxiv["title"]) == 2
    capped = [u for u in res.unresolved if u.reason.startswith("not looked up")]
    assert [u.line for u in capped] == titles[2:]


def test_import_reference_cap(fake_arxiv, monkeypatch):
    monkeypatch.setattr(importer, "MAX_REFERENCES", 2)
    res = importer.import_references(ImportRequest(text="2501.12948\n2612.08461\n2611.30325\n2501.00001"))
    assert len(res.added) == 2
    assert res.unresolved[0].line == "2611.30325 (and 1 more)" and "at most 2" in res.unresolved[0].reason


def test_import_arxiv_down(monkeypatch):
    def boom(_):
        raise arxiv.ArxivError("arXiv API unavailable after 3 attempts: HTTP 503")

    monkeypatch.setattr(arxiv, "fetch_metadata", boom)
    monkeypatch.setattr(arxiv, "search_title", boom)
    res = importer.import_references(ImportRequest(text="2501.12948\nfirst long title here\nsecond long title here"))
    assert res.added == [] and len(res.unresolved) == 3
    assert all("unavailable" in u.reason for u in res.unresolved)


@respx.mock
def test_import_bibtex_over_http(fixture_text, monkeypatch):
    monkeypatch.setattr(arxiv, "_last_request_at", 0.0)
    respx.get(arxiv.API_URL).mock(return_value=httpx.Response(200, text=fixture_text("arxiv_query.xml")))
    res = importer.import_references(ImportRequest(text=BIBTEX, status="reading"))
    # Non-arXiv entries become papers (docs/PROJECTS.md); only the title-less entry is unresolved.
    assert sorted(p.id for p in res.added) == ["2501.12948", "2611.30325", "bib:vaswani2017attention"]
    assert all(p.status == "reading" for p in res.added)
    assert [(u.line, u.reason) for u in res.unresolved] == [("@article{nourl}", "BibTeX entry has no title")]
    bib = papers.get_paper("bib:vaswani2017attention")
    assert bib["source"] == "import" and bib["venue"] == "NeurIPS" and bib["bibtex_source"] == "imported"
    assert bib["cite_key"] == "vaswani2017attention" and bib["bibtex"].startswith("@inproceedings{vaswani2017attention,")
    ds = papers.get_paper("2501.12948")       # arXiv entry: imported BibTeX kept, the user's key claimed
    assert ds["cite_key"] == "guo2025deepseek" and ds["bibtex_source"] == "imported"


def test_add_paper(fake_arxiv, guard):
    d, created = importer.add_paper(AddPaperRequest(ref="https://arxiv.org/abs/2501.12948v2", priority=2, tags=["X"]))
    assert created and d.id == "2501.12948" and d.priority == 2 and d.tags == ["x"] and d.source == "manual"
    assert outbox_pending() == ["2501.12948"]
    d2, created2 = importer.add_paper(AddPaperRequest(ref="2501.12948", status="done"))
    assert not created2 and d2.status == "to_read"
    d3, created3 = importer.add_paper(AddPaperRequest(ref="Verifiable on-policy distillation", push_to_alphaxiv=False))
    assert created3 and d3.id == "2611.30325"
    assert outbox_pending() == ["2501.12948"]
    for ref, code in [("https://openreview.net/forum?id=1", 400), ("xy", 400), ("2501.99999", 404),
                      ("a title nobody wrote", 404), ("   ", 400)]:
        with pytest.raises(importer.RefError) as ei:
            importer.add_paper(AddPaperRequest(ref=ref))
        assert ei.value.status_code == code, ref


def test_add_paper_arxiv_down(monkeypatch):
    def boom(_):
        raise arxiv.ArxivError("down")

    monkeypatch.setattr(arxiv, "fetch_metadata", boom)
    with pytest.raises(importer.RefError) as ei:
        importer.add_paper(AddPaperRequest(ref="2501.12948"))
    assert ei.value.status_code == 502


# ------------------------------------------------------------------------------------------------
# Jobs
# ------------------------------------------------------------------------------------------------
def test_enrich_job_fills_metadata_keeps_user_fields(fake_arxiv, metas):
    pid, _ = papers.upsert_paper({"arxiv_id": "2501.12948", "source": "alphaxiv"}, origin="alphaxiv_sync", status="reading")
    papers.update_paper(pid, PaperPatch(notes="mine", tags=["keep"], rating=5))
    papers.upsert_paper({"arxiv_id": "2501.99999", "source": "alphaxiv"}, origin="alphaxiv_sync")
    papers.upsert_paper({**papers.fields_from_meta(metas["2611.30325"]), "source": "import"},
                        origin="import")   # already enriched → not a candidate
    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed)
    job = jobs.get_job(jobs.submit("enrich"))
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["candidates"] == 2 and job["result"]["updated"] == 1 and job["result"]["not_found"] == 1
    p = papers.get_paper(pid)
    assert p["title"].startswith("DeepSeek-R1") and p["abstract"] and p["metadata_fetched_at"]
    assert (p["notes"], p["tags"], p["rating"], p["status"]) == ("mine", ["keep"], 5, "reading")
    assert "2501.99999" in db.get_kv(library_jobs.MISSING_KV)
    embed_job = jobs.last_job("embed")
    assert embed_job and embed_job["status"] == "succeeded" and embed_job["result"]["embedded"] >= 1
    # the unknown id is not retried for a while
    again = jobs.get_job(jobs.submit("enrich"))
    assert again["result"]["candidates"] == 0
    assert [sorted(b) for b in fake_arxiv["fetch"]] == [["2501.12948", "2501.99999"]]


def test_enrich_job_fails_when_arxiv_down(monkeypatch):
    papers.upsert_paper({"arxiv_id": "2501.12948", "source": "alphaxiv"}, origin="alphaxiv_sync")

    def boom(_):
        raise arxiv.ArxivError("down")

    monkeypatch.setattr(arxiv, "fetch_metadata", boom)
    job = jobs.get_job(jobs.submit("enrich"))
    assert job["status"] == "failed" and "down" in job["error"]


def test_embed_job(fake_arxiv):
    papers.upsert_paper({"arxiv_id": "2501.12948", "title": "A paper", "source": "manual"}, origin="ui")
    job = jobs.get_job(jobs.submit("embed"))
    assert job["status"] == "failed" and "unavailable" in job["error"]      # no real model under pytest
    embeddings.set_backend(embeddings.hashed_bow_embed, embeddings.hashed_bow_embed)
    job = jobs.get_job(jobs.submit("embed"))
    assert job["status"] == "succeeded" and job["result"]["embedded"] == 1 and "embedded 1/1" in job["log"]
    db.update_settings({"semantic_search": False})
    job = jobs.get_job(jobs.submit("embed"))
    assert job["status"] == "succeeded" and job["result"]["embedded"] == 0
